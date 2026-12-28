"""Translate validated SCIM resources into one source's directory, under its registration lock."""
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import F, Prefetch, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower
from django.utils import timezone
from scim2_models import (
    EnterpriseUser, Group, InvalidFilterException, InvalidValueException, Meta, MutabilityException,
    NotFoundException, Path, PreconditionFailedException, Resource, UniquenessException, User,
)
from scim2_models.path import CompareOperator, Comparison, LogicalExpr, LogicalOperator
from scim2_server.storage import ScimStorage, SearchPage

from .directory_identity import apply_directory_status
from .identity_groups import refresh_directory_groups
from .login_sessions import digest
from .models import DirectoryGroup, DirectoryUser, IdentityAuditEvent


_PROFILE = {"name", "display_name", "nick_name", "emails", "title", "user_type",
            "preferred_language", "locale", "timezone"}


def _user_schema():
    # Publish and validate the same profile fields. Use the library's core
    # types and mutability rules, including the write-only password placeholder.
    schema = User.to_schema()
    names = {User.model_fields[field].serialization_alias for field in _PROFILE}
    names.update({"userName", "active", "password", "groups"})
    schema.attributes = [a for a in schema.attributes if a.name in names]
    return Resource.from_schema(schema)


ProvisionedUser = _user_schema()


def _uuid(value, error=NotFoundException):
    try:
        result = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise error() from None
    if str(result) != value.lower():
        raise error()
    return result


def _identifier(value):
    if not value or value.strip() != value or len(value) > 255 or "\x00" in value:
        raise InvalidValueException()
    return value


def _criteria(expression, node):
    """Map the library's typed equality predicates to parameterized ORM lookups."""
    if isinstance(node, LogicalExpr) and node.op == LogicalOperator.and_:
        result = Q()
        for term in node.terms:
            result &= _criteria(expression, term)
        return result
    if not (isinstance(node, Comparison) and node.op == CompareOperator.eq and isinstance(node.value, str)):
        raise InvalidFilterException()
    binding = expression.resolve_comparison(node.attr_path, strict=False)
    if not binding or "\x00" in node.value:
        raise InvalidFilterException()
    attribute = binding.urn.rpartition(":")[2]
    if attribute == "displayName":
        return Q(folded_display=Lower(Value(node.value)))
    if attribute == "userName":
        return Q(folded_name=Lower(Value(node.value)))
    if attribute == "externalId":
        return Q(external_id=node.value)
    if attribute == "id":
        try:
            return Q(pk=_uuid(node.value))
        except NotFoundException:
            return Q(pk__in=[])
    raise InvalidFilterException()


def _includes(params, model, attribute):
    if params is None:
        return True
    paths = Path[model].iter_paths(include_subattributes=False, attributes=params.attributes,
                                   excluded_attributes=params.excluded_attributes)
    return any(path.attr == attribute for path in paths)


def _etag(row):
    return f'W/"{row.version}"'


def _resource(row):
    user = isinstance(row, DirectoryUser)
    shared = {
        "id": str(row.pk), "external_id": row.external_id or None,
        "meta": Meta(resource_type="User" if user else "Group", created=row.created_at,
                     last_modified=row.modified_at, version=_etag(row)),
    }
    if user:
        groups = [{"value": str(group.pk), "type": "direct", "$ref": f"Groups/{group.pk}",
                   "display": group.display_name} for group in getattr(row, "visible_groups", ())]
        return ProvisionedUser[EnterpriseUser](**shared, **row.profile, user_name=row.user_name,
                                                active=row.active, groups=groups)
    members = [{"value": str(member.pk), "type": "User", "$ref": f"Users/{member.pk}"}
               for member in getattr(row, "visible_members", ())]
    return Group(**shared, display_name=row.display_name, members=members)


class DirectoryStorage(ScimStorage):
    """The HTTP transaction serializes updates, including member lists, by provider."""

    def __init__(self, connection, *, entra):
        self.connection = connection
        self.entra = entra

    def _people(self):
        return DirectoryUser.objects.filter(connection=self.connection, deleted_at__isnull=True)

    def _rows(self, resource_type, parameters=None):
        groups = DirectoryGroup.objects.filter(connection=self.connection, deleted_at__isnull=True)
        people = self._people()
        if resource_type.name == "User":
            if _includes(parameters, ProvisionedUser, "groups"):
                people = people.prefetch_related(Prefetch(
                    "directory_groups", queryset=groups.only("id", "display_name").order_by("pk"),
                    to_attr="visible_groups",
                ))
            return people.alias(folded_name=Lower("user_name"),
                                folded_display=Lower(KeyTextTransform("displayName", "profile")))
        if resource_type.name != "Group":
            raise NotFoundException()
        if _includes(parameters, Group, "members"):
            groups = groups.prefetch_related(Prefetch(
                "members", queryset=people.only("id").order_by("pk"), to_attr="visible_members",
            ))
        return groups.alias(folded_display=Lower("display_name"))

    def _row(self, resource_type, resource_id, expected_version=None, parameters=None):
        row = self._rows(resource_type, parameters).filter(pk=_uuid(resource_id)).first()
        if not row:
            raise NotFoundException()
        if expected_version is not None and _etag(row) != expected_version:
            raise PreconditionFailedException()
        return row

    def get(self, resource_type, resource_id, *, response_parameters=None):
        return _resource(self._row(resource_type, resource_id, parameters=response_parameters))

    def search(self, resource_types, search_request, *, position=None):
        if len(resource_types) != 1:
            raise InvalidFilterException()
        resource_type = resource_types[0]
        rows = self._rows(resource_type, search_request)
        expression = search_request.filter
        if expression:
            rows = rows.filter(_criteria(expression, expression.ast))
        start = (search_request.start_index or 1) - 1
        end = None if search_request.count is None else start + search_request.count
        return SearchPage(rows.count(), [_resource(row) for row in rows.order_by("pk")[start:end]])

    def create(self, resource_type, resource):
        row = self._rows(resource_type).model(connection=self.connection)
        return self._write(row, resource_type, resource, creating=True)

    def update(self, resource_type, resource, *, expected_version=None):
        row = self._row(resource_type, resource.id, expected_version)
        return self._write(row, resource_type, resource, creating=False)

    def _write(self, row, resource_type, resource, *, creating):
        try:
            with transaction.atomic():
                if not creating:
                    row.version += 1
                if isinstance(row, DirectoryUser):
                    self._user(row, resource, creating)
                else:
                    self._group(row, resource)
                self._record(row, "created" if creating else "updated")
        except IntegrityError as error:
            if getattr(error.__cause__, "sqlstate", None) == "23505":
                raise UniquenessException() from None
            raise
        return self.get(resource_type, str(row.pk))

    def _user(self, row, resource, creating):
        row.user_name = _identifier(resource.user_name)
        stable = _identifier(resource.external_id or row.external_id)
        if self.entra:
            stable = str(_uuid(stable, InvalidValueException))
        if not creating and row.external_id != stable:
            raise MutabilityException()
        row.external_id = stable
        restored = creating and self._take_reservation(row)
        if restored and resource.active is None:
            raise InvalidValueException()
        active = resource.active if resource.active is not None else row.active
        changed = active != row.active or restored
        if changed:
            row.status_changed_at = timezone.now()
        row.active = active
        # Neither a placeholder password nor access assertions belong to the directory profile.
        row.profile = resource.model_dump(include=_PROFILE | {"EnterpriseUser"})
        row.save()
        if changed:
            apply_directory_status(self.connection, row)

    def _take_reservation(self, row):
        previous = DirectoryUser.objects.select_for_update().filter(
            connection=self.connection, deleted_at__isnull=False,
            external_id=digest("scim-retired", row.external_id),
        ).order_by("-deleted_at").first()
        if not previous:
            return False
        # Only a re-assignment of the same stable upstream ID can use this reservation.
        row.subject_digest, row.identity_id = previous.subject_digest, previous.identity_id
        row.linked_user_id, row.previous_identity_id = previous.linked_user_id, previous.previous_identity_id
        previous.subject_digest = previous.identity_id = previous.linked_user_id = None
        previous.previous_identity_id = previous.external_id = ""
        previous.save(update_fields=["subject_digest", "identity", "linked_user_id", "previous_identity_id", "external_id"])
        return True

    def _touch_users(self, user_ids, modified_at):
        self._people().filter(pk__in=user_ids).update(version=F("version") + 1, modified_at=modified_at)

    def _group(self, row, resource):
        renamed = row.display_name != resource.display_name
        row.display_name = _identifier(resource.display_name)
        if resource.external_id:
            row.external_id = _identifier(resource.external_id)
        wanted = set()
        for member in resource.members or []:
            if member.type not in (None, "User"):
                raise InvalidValueException()
            wanted.add(_uuid(member.value, InvalidValueException))
        if len(wanted) != self._people().filter(pk__in=wanted).count():
            raise InvalidValueException()
        current = {item.pk for item in getattr(row, "visible_members", ())}
        row.save()
        changed = current ^ wanted
        if changed:
            row.members.set(wanted)
            if self.connection.managed:
                refresh_directory_groups(self.connection, changed)
        self._touch_users(current | wanted if renamed else changed, row.modified_at)

    def delete(self, resource_type, resource_id, *, expected_version=None):
        row = self._row(resource_type, resource_id, expected_version)
        row.deleted_at = timezone.now()
        row.version += 1
        if isinstance(row, DirectoryUser):
            row.active = False
            row.status_changed_at = row.deleted_at
            row.external_id = digest("scim-retired", row.external_id)
            row.user_name = ""
            row.profile = {}
            row.save()
            row.directory_groups.filter(connection=self.connection).update(
                version=F("version") + 1, modified_at=row.deleted_at,
            )
            row.directory_groups.clear()
            apply_directory_status(self.connection, row)
            related = {row.pk}
        else:
            related = {member.pk for member in row.visible_members}
            row.external_id = row.display_name = ""
            row.save()
            row.members.clear()
            self._touch_users(related, row.deleted_at)
        if self.connection.managed:
            refresh_directory_groups(self.connection, related)
        self._record(row, "deleted")

    def _record(self, row, event):
        IdentityAuditEvent.objects.create(
            action="directory_" + event, outcome="success", provider_id=self.connection.pk,
            revision=str(row.version), resource_id=str(row.pk),
            resource_type="directory_user" if isinstance(row, DirectoryUser) else "directory_group",
        )
