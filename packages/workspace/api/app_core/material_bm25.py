"""Rank only segments from the caller's current, authorized representations."""
from django.core.exceptions import EmptyResultSet
from django.db import connection

from .material_contract import KnowledgeError
from .material_query_terms import query_terms
from .material_term_index import INDEX_VERSION
from .models import KnowledgeSegment, KnowledgeSegmentTerms


# The API and keyset cursor both use the same integral score. At most 2048
# query bytes keeps even very rare terms within the JSON safe integer range.
SCORE_SCALE = 1_000_000_000
RANK_VERSION = "bm25-1.2-0.75-phrase2-v1"


def _corpus(representations):
    try:
        scope, params = representations.query.sql_with_params()
    except EmptyResultSet:
        scope, params = "SELECT NULL::varchar, NULL::timestamptz WHERE false", ()
    # Only Django-compiled scope SQL, model identifiers and the constant seek
    # expression enter this template. The query and all terms are parameters.
    segments = connection.ops.quote_name(KnowledgeSegment._meta.db_table)
    index = connection.ops.quote_name(KnowledgeSegmentTerms._meta.db_table)
    sql = f"""
        WITH scope(rid, updated) AS MATERIALIZED ({scope}),
        corpus AS MATERIALIZED (
            SELECT s."segmentId" AS sid, a.updated, t.id AS tid, t.length AS dl,
                   s.xmin AS segment_tx, s.ctid AS segment_row, t.xmin AS terms_tx, t.ctid AS terms_row
            FROM scope a JOIN {segments} s ON s.representation_id = a.rid
            LEFT JOIN {index} t ON t.segment_id = s."segmentId"
                AND t.version = %s AND t."textSha256" = s."textSha256"
        ), stats AS (
            SELECT count(*) AS n, count(tid) AS indexed, avg(dl)::float8 AS avgdl,
                   sha256(convert_to(coalesce(string_agg(sid || ':' || extract(epoch FROM updated)::text,
                       ',' ORDER BY sid COLLATE "C"), ''), 'UTF8')) AS fingerprint,
                   sha256(convert_to(coalesce(string_agg(
                       concat_ws('/', segment_tx, segment_row, terms_tx, terms_row),
                       ',' ORDER BY sid COLLATE "C"), ''), 'UTF8')) AS versions
            FROM corpus
        )
    """
    return sql, [*params, INDEX_VERSION], segments, index


def _revision(row):
    complete, fingerprint, versions = row[:3]
    if not complete:
        raise KnowledgeError("material_search_index_unavailable")
    revision = f"{RANK_VERSION}:{INDEX_VERSION}:{bytes(fingerprint).hex()}"
    return revision, bytes(versions)


def ranked_window(representations, query, *, limit, after=None, expected=None):
    """Compute corpus statistics and hits in one statement, including empty pages."""
    folded = query.casefold()
    terms = query_terms(folded)
    page = ""
    seek = []
    if after:
        score, updated, identity = after
        page = "WHERE (-score, -extract(epoch FROM updated), sid) > (%s, -extract(epoch FROM %s::timestamptz), %s)"
        seek = [-score, updated, identity]
    corpus, params, segments, index = _corpus(representations)
    # Carry the timestamp through both scores. Joining weights back to the
    # corpus can compare every hit to every segment on a newly populated index.
    sql = corpus + f""", matched AS MATERIALIZED (
            SELECT c.sid, c.updated, c.dl, q.pos, (t.frequencies ->> q.word)::int AS tf
            FROM unnest(%s::text[]) WITH ORDINALITY AS q(word, pos)
            JOIN {index} t ON t.frequencies ? q.word
            JOIN corpus c ON c.tid = t.id
        ), counts AS (
            SELECT *, count(*) OVER (PARTITION BY pos) AS df FROM matched
        ), weights AS (
            SELECT sid, updated, sum(ln(1.0::float8 + (n - df + 0.5::float8) / (df + 0.5::float8))
                   * ((tf * 2.2::float8) / (tf + 1.2::float8 * (0.25 + 0.75::float8 * dl / avgdl)))
                   ORDER BY pos) AS weight
            FROM counts CROSS JOIN stats GROUP BY sid, updated
            UNION ALL
            SELECT c.sid, c.updated, 2.0::float8
            FROM {segments} s JOIN corpus c ON c.sid = s."segmentId"
            WHERE casefold(s."boundedText" COLLATE "pg_unicode_fast") COLLATE "C" LIKE %s
        ), ranked AS (
            SELECT sid, updated, round(sum(weight) * %s)::bigint AS score
            FROM weights GROUP BY sid, updated
        ), hits AS (
            SELECT * FROM ranked {page} ORDER BY score DESC, updated DESC, sid LIMIT %s
        )
        SELECT stats.indexed = stats.n, stats.fingerprint, stats.versions, hits.sid, hits.updated, hits.score
        FROM stats LEFT JOIN hits ON true ORDER BY hits.score DESC, hits.updated DESC, hits.sid
    """
    phrase = "%" + connection.ops.prep_for_like_query(folded) + "%"
    with connection.cursor() as db:
        db.execute(sql, [*params, terms, phrase, SCORE_SCALE, *seek, limit])
        rows = db.fetchall()
    revision, versions = _revision(rows[0])
    if expected is not None and revision != expected:
        raise KnowledgeError("material_search_refresh_required")
    hits = [(sid, updated, score) for _, _, _, sid, updated, score in rows if sid is not None]
    return hits, revision, versions


def load_window(representations, query, **options):
    hits, revision, versions = ranked_window(representations, query, **options)
    return _load_hits(hits), revision, versions


def recheck_window(representations, revision, versions, pool):
    # PostgreSQL row versions invalidate the short-lived ranking only. Reload
    # the candidate bytes for material_rerank's digest check on every dispatch.
    corpus, params, _, _ = _corpus(representations)
    with connection.cursor() as db:
        db.execute(corpus + "SELECT indexed = n, fingerprint, versions FROM stats", params)
        if _revision(db.fetchone()) != (revision, versions):
            raise KnowledgeError("material_search_refresh_required")
    return _load_hits([(row.pk, row._source_updated_at, row._score) for row in pool])


def _load_hits(hits):
    indexed = KnowledgeSegment.objects.in_bulk([sid for sid, _, _ in hits])
    if len(indexed) != len(hits):
        raise KnowledgeError("material_search_refresh_required")
    window = []
    for sid, updated, score in hits:
        segment = indexed[sid]
        segment._source_updated_at = updated
        segment._score = score
        window.append(segment)
    return window
