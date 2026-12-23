"""PostgreSQL 18 search over current authorized representations, with bounded preparation."""
from dataclasses import dataclass

from django.conf import settings
from django.core import signing
from django.db.models import (BigIntegerField, Case, DateTimeField, Exists, F, Func, JSONField,
                             OuterRef, Q, QuerySet, Subquery, TextField, Value, When)
from django.db.models.functions import Collate
from django.utils.dateparse import parse_datetime

from . import material_access, material_evidence, material_rerank
from .library_materials import library_descriptor, personal_library_allowed
from .material_contract import MATERIAL_SCOPES, BoundInput, KnowledgeError, sha256_bytes
from .material_delivery import fits_page
from .material_identity import canonical_json, representation_id, require_representation_input
from .material_operations import create_operations
from .material_query_terms import query_terms as _query_terms
from .material_search_index import search_snapshot_time
from .models import DerivedRepresentation, KnowledgeSegment, MaterialProcessingTask, SourceObject, UserLibraryObject
from .shared_materials import (current_shared_source_ids, shared_descriptor, shared_material_objects,
                               shared_materials_changed)


PROCESSING_PAGE_SIZE = 20
SEARCH_CURSOR_SCHEMA = "workspace.material.search.cursor.v4"
PROCESSING_CURSOR_SCHEMA = "workspace.material.processing.cursor.v2"
# Only the explicit generic archive MIME has a known unsupported content route.
# All other formats are left to the existing processor and its durable failure.
UNSUPPORTED_TYPES = {"application/zip"}


class TermOccurrences(Func):
    """A flat parameterized SQL sum, including queries with many distinct terms."""
    output_field = BigIntegerField()

    def __init__(self, folded, terms):
        from django.contrib.postgres.fields import ArrayField
        super().__init__(folded, Value(terms, output_field=ArrayField(TextField())))

    def as_postgresql(self, compiler, _connection, **extra_context):
        folded, params = compiler.compile(self.source_expressions[0])
        terms, term_params = compiler.compile(self.source_expressions[1])
        term = 'casefold(term.value COLLATE "pg_unicode_fast") COLLATE "C"'
        sql = (f"(SELECT COALESCE(SUM((char_length({folded}) - "
               f"char_length(replace({folded}, {term}, ''))) / char_length({term})), 0)::bigint "
               f"FROM unnest({terms}) AS term(value))")
        return sql, [*params, *params, *term_params]


@dataclass
class SearchScope:
    owners: dict[str, tuple[str, QuerySet]]
    attachments: dict[str, BoundInput]
    effective: dict
    shared_source_ids: tuple[str, ...] | None = None

    def bindings(self):
        return [{"inputRef": item.resolved["inputRef"], "representationId": item.representation_id}
                for item in self.attachments.values()]


@dataclass(frozen=True)
class Selection:
    scope: str
    input_refs: tuple[str, ...] | None

    def payload(self):
        return {"scope": self.scope, "inputRefs": list(self.input_refs) if self.input_refs is not None else None}


@dataclass(frozen=True)
class RankedSearch:
    query: str
    ranking: str
    limit: int

    def payload(self):
        return {"query": self.query, "ranking": self.ranking, "limit": self.limit}


def _selection_digest(access, sources):
    value = {"runId": access.agent_run.pk, "authorizationDigest": access.authorization_digest,
             "specDigest": access.spec_digest, "effectiveScope": sources.effective,
             "sharedSourceIds": sources.shared_source_ids, "bindings": sources.bindings()}
    value["bindings"].sort(key=lambda item: item["inputRef"])
    return sha256_bytes(canonical_json(value))


def _cursor_signer(schema):
    return signing.Signer(salt=schema, fallback_keys=[])


def _decode_cursor(token, schema):
    try:
        value = _cursor_signer(schema).unsign_object(token)
        as_of = parse_datetime(value["asOf"])
        if as_of is None or as_of.utcoffset() is None:
            raise ValueError
        value["asOf"] = as_of
        refs = value["selection"]["inputRefs"]
        value["selection"] = Selection(value["selection"]["scope"], tuple(refs) if refs is not None else None)
        if schema == SEARCH_CURSOR_SCHEMA:
            score, updated, segment_id = value["after"]
            updated = parse_datetime(updated)
            if updated is None or updated.utcoffset() is None:
                raise ValueError
            value["after"] = (score, updated, segment_id)
            value["search"] = RankedSearch(**value["search"])
        return value
    except (signing.BadSignature, KeyError, ValueError, TypeError, IndexError):
        raise KnowledgeError("material_search_cursor_invalid", 400) from None


def _cursor(schema, selection, authorization, as_of, after, search=None, revision=None,
            *, reranked=False, ordering=None):
    payload = {"selection": selection.payload(), "authorization": authorization,
               "asOf": as_of.isoformat(), "after": after}
    if search is not None:
        payload["search"] = search.payload()
    if revision is not None:
        payload["rankingRevision"] = revision
    if reranked:
        payload["reranked"] = True
        payload["ordering"] = ordering
    return _cursor_signer(schema).sign_object(payload, compress=True)


def _bindings(access, refs, *, skip_unavailable_shared_attachments=False):
    requests = material_access.binding_requests_for_refs(access, refs)
    return material_access.bind_inputs(access.agent_run, access.authorization_digest, requests, access.spec_digest,
                                       skip_unavailable_shared_attachments=skip_unavailable_shared_attachments)


def _scope(access, selection):
    scope, refs = selection.scope, selection.input_refs
    personal = personal_library_allowed(access.agent_run)
    if scope == "library" and not personal:
        raise KnowledgeError("knowledge_input_not_authorized", 403)
    if refs is not None:
        selected = _bindings(access, list(refs))
        bindings = {}
        effective = set()
        for item in selected:
            if item.representation_id not in bindings or item.is_attachment:
                bindings[item.representation_id] = item
            if item.is_attachment:
                effective.add("attached")
            elif item.input_identity["ownerKind"] == "sourceObject":
                effective.add("shared")
            else:
                effective.add("library")
        return SearchScope({}, bindings, {"selection": "explicit", "sources": sorted(effective)})
    declared = material_access.declared_inputs_for_run(access.agent_run)
    owners = {}
    if personal and scope in {"all", "library"}:
        owners["userLibraryObject"] = ("library", UserLibraryObject.objects.filter(
            owner_id=access.agent_run.user_id, status="ready").exclude(objectKind="folder"))
    source_ids = current_shared_source_ids(access.agent_run) if scope in {"all", "shared"} else None
    attached_refs = []
    if scope in {"all", "attached"}:
        attached_refs = [ref for ref, item in declared.items() if item["inputIdentity"]["ownerKind"] not in owners]
    if scope == "shared":
        source_objects = {item["inputIdentity"]["ownerId"]: ref for ref, item in declared.items()
                          if item["inputIdentity"]["ownerKind"] == "sourceObject"}
        attached_refs = [source_objects[owner_id] for owner_id in SourceObject.objects.filter(
            source_id__in=source_ids, pk__in=source_objects,
        ).values_list("pk", flat=True)]
    attachments = {item.representation_id: item for item in _bindings(
        access, attached_refs, skip_unavailable_shared_attachments=scope in {"all", "shared"})}
    if source_ids:
        attached_source_objects = [item.owner.pk for item in attachments.values()
                                   if item.input_identity["ownerKind"] == "sourceObject"]
        shared = shared_material_objects(access.agent_run).filter(source_id__in=source_ids)
        owners["sourceObject"] = ("shared", shared.exclude(pk__in=attached_source_objects))
    effective = {position for position, _queryset in owners.values()}
    if scope in {"all", "attached"}:
        effective.add("attached")
    return SearchScope(owners, attachments, {"selection": scope, "sources": sorted(effective)}, source_ids)


def _owner_representations(access, owner_kind):
    return DerivedRepresentation.objects.filter(ownerKind=owner_kind, ownerId=OuterRef("pk"),
        ownerContentGeneration=OuterRef("contentGeneration"), ownerSha256=OuterRef("sha256"),
        processingSpecification_id=access.spec_digest)


def _task_failure_query(access, owner_kind):
    as_json = lambda field: Func(OuterRef(field), function="to_jsonb", output_field=JSONField())
    return MaterialProcessingTask.objects.filter(payload__specDigest=access.spec_digest,
        payload__inputIdentity__ownerKind=owner_kind, payload__inputIdentity__ownerId=as_json("pk"),
        payload__inputIdentity__generation=as_json("contentGeneration"), payload__inputIdentity__sha256=as_json("sha256")).filter(
            Q(status__in=["failed", "completed"]) | ~Q(executionBackend="platform"))


def _eligible_q(max_bytes):
    return ~Q(contentType__in=UNSUPPORTED_TYPES) & Q(sizeBytes__lte=max_bytes)


def _preparation_error(owner, max_bytes):
    if owner.sizeBytes is None or owner.sizeBytes > max_bytes:
        return "material_input_too_large"
    if owner.contentType in UNSUPPORTED_TYPES:
        return "material_format_unsupported"
    return None


def _task_error(task):
    if task is None:
        return None
    if task.executionBackend != "platform":
        return "material_task_backend_conflict"
    if task.status == "failed":
        return task.errorCode or "material_processing_failed"
    if task.status == "completed":
        return "material_processing_result_missing"
    return None


def _representations(access, scope):
    matches = Q(pk__in=list(scope.attachments))
    updated = [When(pk=key, then=Value(material_evidence.owner_updated_at(item.owner)))
               for key, item in scope.attachments.items()]
    for owner_kind, (_position, queryset) in scope.owners.items():
        owner = queryset.filter(pk=OuterRef("ownerId"), contentGeneration=OuterRef("ownerContentGeneration"),
                                sha256=OuterRef("ownerSha256"))
        matches |= Q(ownerKind=owner_kind) & Q(Exists(owner))
        updated.append(When(ownerKind=owner_kind, then=Subquery(owner.values("updatedAt")[:1])))
    return DerivedRepresentation.objects.filter(processingSpecification_id=access.spec_digest).filter(matches).annotate(
        _source_updated_at=Case(*updated, output_field=DateTimeField()))


def _searchable_representations(representations, as_of):
    return representations.filter(createdAt__lte=as_of, _source_updated_at__lte=as_of).filter(
        Q(searchChunkedAt__isnull=True) | Q(searchChunkedAt__lte=as_of),
    )


def _bm25_scope(access, scope, as_of):
    # Attachments override their owner timestamp. Keep the same precedence
    # as coverage when explicit inputs and searchable owners overlap.
    if scope.attachments or not scope.owners:
        return _searchable_representations(_representations(access, scope), as_of).order_by().values(
            "representationId", "_source_updated_at",
        )

    # Start with the authorized owners so PostgreSQL evaluates source grants
    # once per scope, instead of per representation. The unique input/spec
    # constraint gives each owner at most one representation. Unindexed
    # owners yield NULL and cannot join a segment in the corpus.
    branches = []
    for kind, (_, owners) in scope.owners.items():
        matches = _owner_representations(access, kind).filter(createdAt__lte=as_of).filter(
            Q(searchChunkedAt__isnull=True) | Q(searchChunkedAt__lte=as_of),
        )
        branches.append(owners.filter(updatedAt__lte=as_of).order_by().values(
            representationId=Subquery(matches.values("pk")), _source_updated_at=F("updatedAt"),
        ))
    return branches[0].union(*branches[1:], all=True) if len(branches) > 1 else branches[0]


def _coverage(access, scope, representations, as_of, shared_changed):
    max_bytes = access.processing_specification["options"]["maxInputBytes"]
    indexed = representations.count()
    searched = _searchable_representations(representations, as_of).count()
    failed = unsupported = unprocessed = total = 0
    for owner_kind, (_position, queryset) in scope.owners.items():
        sources = queryset.annotate(_indexed=Exists(_owner_representations(access, owner_kind)),
                                    _failed=Exists(_task_failure_query(access, owner_kind)))
        total += sources.count()
        missing = sources.filter(_indexed=False)
        unsupported += missing.exclude(_eligible_q(max_bytes)).count()
        eligible = missing.filter(_eligible_q(max_bytes))
        failed += eligible.filter(_failed=True).count()
        unprocessed += eligible.filter(_failed=False).count()
    present = set(DerivedRepresentation.objects.filter(pk__in=scope.attachments, processingSpecification_id=access.spec_digest).values_list("pk", flat=True))
    tasks = MaterialProcessingTask.objects.in_bulk(set(scope.attachments) - present)
    for key, item in scope.attachments.items():
        total += 1
        if key in present:
            continue
        if _preparation_error(item.owner, max_bytes):
            unsupported += 1
        elif _task_error(tasks.get(key)):
            failed += 1
        else:
            unprocessed += 1
    changed = shared_changed or representations.filter(
        Q(createdAt__gt=as_of) | Q(_source_updated_at__gt=as_of) | Q(searchChunkedAt__gt=as_of),
    ).exists()
    if "userLibraryObject" in scope.owners:
        # Include tombstones: a source removed during a sweep must require refresh too.
        changed = changed or UserLibraryObject.objects.filter(owner_id=access.agent_run.user_id, updatedAt__gt=as_of).exclude(objectKind="folder").exists()
    complete = not (unprocessed or failed or unsupported or changed) and searched == total
    return {"totalMaterials": total, "indexedMaterials": indexed, "searchedMaterials": searched,
            "unprocessedMaterials": unprocessed, "failedMaterials": failed, "unsupportedMaterials": unsupported,
            "complete": complete, "refreshRequired": changed}


def _owner_descriptor(run, owner_kind, owner):
    return shared_descriptor(owner) if owner_kind == "sourceObject" else library_descriptor(run, owner)


def _processing_page(access, scope, after, selection, authorization, as_of):
    max_bytes = access.processing_specification["options"]["maxInputBytes"]
    candidates = []
    present = set(DerivedRepresentation.objects.filter(pk__in=scope.attachments, processingSpecification_id=access.spec_digest).values_list("pk", flat=True))
    for key, item in scope.attachments.items():
        position = "attached|" + item.resolved["inputRef"]
        if key not in present and position > after:
            candidates.append((position, item.resolved["inputRef"], key, item.owner))
    for owner_kind, (position, queryset) in scope.owners.items():
        prefix = position + "|"
        if after and after.split("|", 1)[0] > position:
            continue
        missing = queryset.annotate(_indexed=Exists(_owner_representations(access, owner_kind))).filter(_indexed=False)
        if after.startswith(prefix):
            missing = missing.filter(pk__gt=after.split("|", 1)[1])
        for owner in missing.order_by("pk")[:PROCESSING_PAGE_SIZE + 1]:
            resolved = _owner_descriptor(access.agent_run, owner_kind, owner)
            identity = {"ownerKind": owner_kind, "ownerId": owner.pk, "generation": owner.contentGeneration, "sha256": owner.sha256}
            candidates.append((prefix + owner.pk, resolved["inputRef"], representation_id(identity, access.spec_digest), owner))
    candidates.sort(key=lambda value: value[0])
    page = candidates[:PROCESSING_PAGE_SIZE]
    tasks = MaterialProcessingTask.objects.in_bulk([value[2] for value in page])
    missing, failures = [], []
    for _position, ref, identity, owner in page:
        error = _preparation_error(owner, max_bytes) or _task_error(tasks.get(identity))
        if error:
            failures.append({"inputRef": ref, "errorCode": error})
        else:
            missing.append({"inputRef": ref, "representationId": identity})
    operations = create_operations(access, missing) if missing else []
    cursor = (_cursor(PROCESSING_CURSOR_SCHEMA, selection, authorization, as_of, page[-1][0])
              if len(candidates) > PROCESSING_PAGE_SIZE else None)
    return {"operations": operations, "failures": failures, "nextCursor": cursor}


def _fold_material_text(expression):
    return Collate(Func(Collate(expression, "pg_unicode_fast"), function="casefold", output_field=TextField()), "C")


def _ranked_segments(representations, query):
    folded = _fold_material_text(F("boundedText"))
    folded_query = query.casefold()
    phrase = _fold_material_text(Value(folded_query))
    terms = _query_terms(folded_query)
    candidates = Q()
    for literal in dict.fromkeys([*terms, folded_query]):
        candidates |= Q(_folded__contains=_fold_material_text(Value(literal)))
    current = representations.filter(pk=OuterRef("representation_id"))
    authorized = KnowledgeSegment.objects.filter(representation_id__in=representations.values("pk"))
    return authorized.alias(_folded=folded).filter(candidates).annotate(
        _source_updated_at=Subquery(current.values("_source_updated_at")[:1], output_field=DateTimeField()),
        _score=TermOccurrences(F("_folded"), terms) + Case(
            When(condition=Q(_folded__contains=phrase), then=Value(2)), default=Value(0), output_field=BigIntegerField()),
    ).filter(_score__gt=0)


def search_library_materials(access, refresh=None, /, *, query=None, scope=None, input_refs=None, ranking=None, limit=None,
                             cursor=None, processing_cursor=None):
    if cursor is not None or processing_cursor is not None:
        if ((cursor is not None and processing_cursor is not None)
                or any(value is not None for value in (query, scope, input_refs, ranking, limit))):
            raise KnowledgeError("knowledge_search_arguments_invalid", 400)
        schema = SEARCH_CURSOR_SCHEMA if cursor is not None else PROCESSING_CURSOR_SCHEMA
        position = _decode_cursor(cursor if cursor is not None else processing_cursor, schema)
        selection = position["selection"]
        search = position.get("search")
        as_of = position["asOf"]
    else:
        ranking = "relevance" if ranking is None else ranking
        limit = 10 if limit is None else limit
        if (not isinstance(query, str) or not query.strip() or len(query.encode("utf-8")) > 2048
                or ranking not in {"relevance", "recent"} or type(limit) is not int or not 1 <= limit <= 20
                or (scope is not None and scope not in MATERIAL_SCOPES)
                or (scope is not None and input_refs is not None)):
            raise KnowledgeError("knowledge_search_arguments_invalid", 400)
        if input_refs is not None and (
            not isinstance(input_refs, list) or len(input_refs) > 128
            or any(not isinstance(ref, str) or not ref for ref in input_refs)
            or len(set(input_refs)) != len(input_refs)
        ):
            raise KnowledgeError("knowledge_search_inputs_invalid", 400)
        selection = Selection(scope or "all", tuple(sorted(input_refs)) if input_refs is not None else None)
        search = RankedSearch(query, ranking, limit)
        position = None
        as_of = None

    sources = _scope(access, selection)
    if as_of is None:
        as_of = search_snapshot_time()
    authorization = _selection_digest(access, sources)
    if position is not None and position["authorization"] != authorization:
        raise KnowledgeError("material_search_refresh_required", 409)
    shared_changed = shared_materials_changed(access.agent_run, sources.shared_source_ids, as_of)
    representations = _representations(access, sources)
    coverage = _coverage(access, sources, representations, as_of, shared_changed)
    result = {"effectiveScope": sources.effective, "coverage": coverage,
              "processingSpecification": access.processing_specification}
    preparation = None
    if cursor is None:
        preparation = _processing_page(access, sources, position["after"] if position else "",
                                        selection, authorization, as_of)
        result["preparation"] = preparation
    if search is not None:
        result.update(status="not_searchable", query=search.query, ranking=search.ranking,
                      hits=[], page={"nextCursor": None})
        revision = position.get("rankingRevision") if position else None
        use_bm25 = settings.MATERIAL_BM25_ENABLED and search.ranking == "relevance"
        if cursor is not None and (use_bm25 != (revision is not None)
                                   or (use_bm25 and not coverage["searchedMaterials"])):
            raise KnowledgeError("material_search_refresh_required")
        if coverage["searchedMaterials"]:
            after = position["after"] if position else None
            rerank = use_bm25 and refresh is not None and material_rerank.enabled(access.agent_run)
            if position and rerank != position.get("reranked", False):
                raise KnowledgeError("material_search_refresh_required")
            if rerank:
                search = RankedSearch(search.query, search.ranking, min(search.limit, material_rerank.PAGE))
            ordering = tail = None
            if use_bm25:
                from .material_bm25 import load_window, recheck_window

                resume = position.get("ordering") if position else None
                first_pool = rerank and (not position or resume is not None)
                window, revision, versions = load_window(
                    _bm25_scope(access, sources, as_of), search.query,
                    limit=(material_rerank.POOL if first_pool else search.limit) + 1,
                    after=None if first_pool else after, expected=revision)
                if first_pool:
                    pool = window[:material_rerank.POOL]

                    def revalidate():
                        current, call_pk = refresh()
                        scope_now = _scope(current, selection)
                        if _selection_digest(current, scope_now) != authorization:
                            raise KnowledgeError("material_search_refresh_required")
                        live = _bm25_scope(current, scope_now, as_of)
                        candidates = recheck_window(live, revision, versions, pool)
                        material_rerank.verify_inputs(candidates, scope_now.attachments, current.spec_digest)
                        return current, candidates, call_pk

                    # Resume the ordinary keyset at the original pool boundary.
                    if len(window) > material_rerank.POOL:
                        tail = window[material_rerank.POOL - 1]
                    window, ordering = material_rerank.order_window(
                        window, search.query, resume, revalidate, access.agent_run.workspace_id,
                    )
            else:
                searchable = _searchable_representations(representations, as_of)
                window = _lexical_window(searchable, search, after)
            result = _ranked_page(access, sources, window, search, selection, authorization, as_of, result, revision,
                                  rerank, ordering, tail)
    if (sources.shared_source_ids is not None
            and current_shared_source_ids(access.agent_run) != sources.shared_source_ids):
        raise KnowledgeError("material_search_refresh_required", 409)
    # Persist the authorization dependencies of replay, including empty results and preparation.
    bindings = sources.bindings()
    if preparation:
        by_ref = {binding["inputRef"]: binding for binding in bindings}
        prepared_refs = {item["inputRef"] for key in ("operations", "failures") for item in preparation[key]}
        bindings.extend(material_access.binding_requests_for_refs(access, sorted(prepared_refs.difference(by_ref))))
    result["_scope"] = {"sharedSourceIds": sources.shared_source_ids, "bindings": bindings}
    return result


def _lexical_window(searchable, search, after):
    matches = _ranked_segments(searchable, search.query)
    recent = search.ranking == "recent"
    if after:
        score, updated, segment_id = after
        if recent:
            matches = matches.filter(Q(_source_updated_at__lt=updated) | Q(_source_updated_at=updated, _score__lt=score)
                                     | Q(_source_updated_at=updated, _score=score, segmentId__gt=segment_id))
        else:
            matches = matches.filter(Q(_score__lt=score) | Q(_score=score, _source_updated_at__lt=updated)
                                     | Q(_score=score, _source_updated_at=updated, segmentId__gt=segment_id))
    order = ("-_source_updated_at", "-_score", "segmentId") if recent else ("-_score", "-_source_updated_at", "segmentId")
    return list(matches.order_by(*order).only(
        "segmentId", "representation", "ordinal", "boundedText", "canonicalSpanText", "locator", "textSha256",
        "contextSpans",
    )[:search.limit + 1])


def _ranked_page(access, sources, window, search, selection, authorization, as_of, result, revision,
                 rerank, ordering, tail):
    selected = window[:search.limit]
    representation_fields = ("representationId", "ownerKind", "ownerId", "ownerContentGeneration",
                             "ownerSha256", "processingSpecification", "manifest")
    representations = DerivedRepresentation.objects.only(*representation_fields).in_bulk(
        {item.representation_id for item in selected})
    result["status"] = "hits" if window else "no_hits"
    attachments = {segment.representation_id for segment in selected} & sources.attachments.keys()
    checks = [{"inputRef": sources.attachments[key].resolved["inputRef"], "representationId": key}
              for key in sorted(attachments)]
    bindings = {item.representation_id: item for item in material_access.bind_inputs(
        access.agent_run, access.authorization_digest, checks, access.spec_digest)}

    for index, segment in enumerate(selected):
        representation = representations[segment.representation_id]
        bound = bindings.get(representation.pk)
        if bound is None:
            _position, queryset = sources.owners[representation.ownerKind]
            owner = queryset.filter(pk=representation.ownerId, contentGeneration=representation.ownerContentGeneration,
                                    sha256=representation.ownerSha256).first()
            if owner is None or material_evidence.owner_updated_at(owner) > as_of:
                raise KnowledgeError("material_search_refresh_required", 409)
            ref = _owner_descriptor(access.agent_run, representation.ownerKind, owner)["inputRef"]
            bound = material_access.bind_inputs(access.agent_run, access.authorization_digest,
                [{"inputRef": ref, "representationId": representation.pk}], access.spec_digest)[0]
            bindings[representation.pk] = bound
        require_representation_input(representation, bound)
        hit = material_evidence.search_evidence(segment, bound, representation, segment._score)
        locator = hit["locator"]
        hit["readMaterial"] = {"input_ref": hit["inputRef"], "representation_id": hit["representationId"],
                               "start_line": locator["startLine"]}
        next_cursor = None
        more = index + 1 < len(window)
        if more or tail is not None:
            anchor = segment if more else tail
            next_cursor = _cursor(SEARCH_CURSOR_SCHEMA, selection, authorization, as_of,
                                  [anchor._score, anchor._source_updated_at.isoformat(), anchor.pk], search, revision,
                                  reranked=rerank, ordering=ordering.advance(index + 1) if ordering and more else None)
        candidate = {**result, "hits": [*result["hits"], hit], "page": {"nextCursor": next_cursor}}
        if not fits_page(candidate):
            if not result["hits"]:
                raise KnowledgeError("material_result_metadata_exceeds_budget")
            break
        result = candidate
    return result
