"""An administrator selects a trusted reference. Only public protocol settings enter a revision."""

from typing import Annotated

from django.conf import settings
from pydantic import Field

from .identity_contract import SsoRejected
from .protocol_config import (
    CasProvider, CasSettings, OidcProvider, OidcSettings, SamlEndpoints, SamlProvider, SignInPolicy,
    WorkspaceId, configuration_digest,
)


ReferenceName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")]


class ManagedPolicy(SignInPolicy):
    client_secret_ref: ReferenceName
    workspace_ids: list[WorkspaceId] = Field(min_length=1)

    def revision_data(self):
        return self.model_dump(by_alias=True)

    def source(self, provider_id):
        return self.identity_source(provider_id, configuration_digest([provider_id, self.revision_data()]), "database")

    def resolve(self, provider_id):
        client = settings.SSO_CLIENT_SECRETS.get(self.client_secret_ref)
        if not client:
            raise SsoRejected("identity_provider_secret_unavailable")
        if not settings.WEB_ORIGIN.startswith("https://"):
            raise SsoRejected("identity_provider_configuration_invalid")
        if self.endpoints() != client.endpoints():
            raise SsoRejected("identity_provider_endpoint_untrusted")
        values = self.model_dump(by_alias=True, exclude={"client_secret_ref"})
        try:
            return MANAGED_PROVIDERS[self.protocol].model_validate({
                **values, **client.model_dump(by_alias=True), "providerId": provider_id, "configuration": self,
            })
        except ValueError:
            raise SsoRejected("identity_provider_configuration_invalid") from None


class OidcConfiguration(ManagedPolicy, OidcSettings):
    pass


class CasConfiguration(ManagedPolicy, CasSettings):
    pass


class SamlConfiguration(ManagedPolicy, SamlEndpoints):
    pass


class ManagedSource:
    @property
    def source(self):
        return self.configuration.source(self.provider_id)

    @property
    def revision(self):
        return self.source.revision


class ManagedOidcProvider(ManagedSource, OidcProvider):
    configuration: OidcConfiguration


class ManagedCasProvider(ManagedSource, CasProvider):
    configuration: CasConfiguration


class ManagedSamlProvider(ManagedSource, SamlProvider):
    configuration: SamlConfiguration


MANAGED_PROVIDERS = {"oidc": ManagedOidcProvider, "cas": ManagedCasProvider, "saml": ManagedSamlProvider}
