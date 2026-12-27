"""Resolve database-managed settings against deployment-owned clients."""

import hashlib
import json
import re

from django.conf import settings
from pydantic import Field, SecretStr, TypeAdapter

from .identity_contract import IdentitySource, ProvisioningMode, SsoRejected
from .managed_protocols import (
    CasConfiguration, ManagedSource, OidcConfiguration, ReferenceName, SamlConfiguration,
)
from .protocol_config import CasEndpoints, OidcClient, SamlClient, WorkspaceId, endpoint
from .sso_config import OAuthEndpoints, OAuthOptions, OAuthProvider, validate_providers


class NamedClient(OAuthEndpoints):
    client_secret: SecretStr

    def endpoints(self):
        return self.model_dump(by_alias=True, exclude={"client_secret"})


_clients = TypeAdapter(NamedClient | OidcClient | SamlClient | CasEndpoints)


def parse_clients(value):
    """Only the deployment can name an upstream or supply a secret."""
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    try:
        entries = json.loads(value or "{}", object_pairs_hook=unique_object)
        if not isinstance(entries, dict):
            raise ValueError
        clients = {}
        for name, data in entries.items():
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name):
                raise ValueError
            client = _clients.validate_python(data)
            if isinstance(client, NamedClient):
                if not client.client_id.strip() or not client.client_secret.get_secret_value().strip():
                    raise ValueError
                for url in (client.authorize_url, client.token_url, client.userinfo_url, client.logout_url):
                    if url is not None:
                        endpoint(url)
                        if not url.startswith("https://"):
                            raise ValueError
            clients[name] = client
        return clients
    except (ValueError, TypeError):
        raise RuntimeError("Invalid named OAuth client configuration") from None


class ProviderConfiguration(OAuthOptions):
    client_secret_ref: ReferenceName
    workspace_ids: list[WorkspaceId] = Field(min_length=1)
    show_login_button: bool = True
    provisioning_mode: ProvisioningMode = "linkOnly"
    target_workspace_id: WorkspaceId | None = None

    def revision_data(self):
        # Keep the canonical bytes of revisions that predate optional settings.
        exclude = {"provisioning_mode", "target_workspace_id"} if self.provisioning_mode == "linkOnly" else set()
        if not self.allowed_attributes:
            exclude.add("allowed_attributes")
        return self.model_dump(by_alias=True, exclude=exclude)

    def source(self, provider_id):
        payload = [provider_id, self.revision_data()]
        revision = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return IdentitySource(
            provider_id=provider_id, display_name=self.display_name, protocol="oauth2", owner="database",
            fingerprint=self.fingerprint, revision=revision, workspace_ids=tuple(self.workspace_ids),
            allowed_attributes=frozenset(self.allowed_attributes),
            show_login_button=self.show_login_button, session_lifetime_seconds=self.session_lifetime_seconds,
            logout_url=self.logout_url, provisioning_mode=self.provisioning_mode,
            target_workspace_id=self.target_workspace_id,
        )

    def resolve(self, provider_id):
        client = settings.SSO_CLIENT_SECRETS.get(self.client_secret_ref)
        if not client:
            raise SsoRejected("identity_provider_secret_unavailable")
        if not settings.WEB_ORIGIN.startswith("https://"):
            raise SsoRejected("identity_provider_configuration_invalid")
        if self.model_dump(by_alias=True, include=set(OAuthEndpoints.model_fields)) != client.endpoints():
            raise SsoRejected("identity_provider_endpoint_untrusted")
        if (not self.display_name.strip() or not self.subject_field.strip() or not self.display_name_field.strip()
                or any("\x00" in value for value in (self.display_name, self.scope, self.subject_field,
                                                     self.display_name_field, *self.workspace_ids))):
            raise SsoRejected("identity_provider_configuration_invalid")
        if self.provisioning_mode == "linkOnly":
            if self.target_workspace_id is not None:
                raise SsoRejected("identity_provider_workspace_invalid")
        else:
            if self.target_workspace_id not in self.workspace_ids:
                raise SsoRejected("identity_provider_workspace_invalid")
            if (self.subject_field == self.display_name_field
                    or self.subject_field.split(".")[-1].casefold() in {
                        "email", "mail", "name", "login", "username", "preferred_username",
                    }):
                raise SsoRejected("identity_provider_configuration_invalid")
        values = self.model_dump(by_alias=True, include=set(OAuthOptions.model_fields))
        try:
            original, = validate_providers([{**values, "providerId": provider_id, "clientSecret": client.client_secret}])
        except RuntimeError:
            raise SsoRejected("identity_provider_configuration_invalid") from None
        return ManagedOAuthProvider(**original.model_dump(by_alias=True), configuration=self)


class ManagedOAuthProvider(ManagedSource, OAuthProvider):
    configuration: ProviderConfiguration


Configuration = ProviderConfiguration | OidcConfiguration | SamlConfiguration | CasConfiguration
parse_configuration = TypeAdapter(Configuration).validate_python


def saved_configurations(provider_id=None):
    from .models import IdentityProviderConfiguration

    rows = IdentityProviderConfiguration.objects.filter(active=True).select_related("provider")
    if provider_id is not None:
        rows = rows.filter(provider_id=provider_id)
    for row in rows.order_by("provider_id"):
        config = parse_configuration(row.configuration)
        source = config.source(row.provider_id)
        if row.revision_id != source.revision or row.provider.fingerprint != source.fingerprint:
            raise SsoRejected("identity_provider_namespace_conflict", 409)
        yield source, config, row.provider


def managed_providers(provider_id=None):
    if not settings.SSO_CLIENT_SECRETS:
        return
    for source, config, _ in saved_configurations(provider_id):
        try:
            yield config.resolve(source.provider_id)
        except SsoRejected:
            # A missing reference must not block other sources or the administrator's repair path.
            continue
