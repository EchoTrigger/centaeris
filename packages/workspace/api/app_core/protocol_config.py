"""Protocol trust settings come from the deployment. Session and admission policy stay shared."""

import hashlib
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic.alias_generators import to_camel

from .identity_contract import AttributePath, IdentitySource, ProvisioningMode


def configuration_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def endpoint(url, *, loopback=False):
    parts = urlsplit(url)
    local = loopback and parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if ((parts.scheme != "https" and not local) or not parts.hostname or parts.port == 0
            or parts.username is not None or parts.password is not None
            or any(c in url for c in ("?", "#", "\\"))
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise ValueError("Invalid sign-in endpoint")
    return url


Label = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f]*\S[^\x00-\x1f]*$")]
WorkspaceId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00]+$")]


class ProtocolFields(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", frozen=True, strict=True,
                              hide_input_in_errors=True, validate_by_name=False)


class SignInPolicy(ProtocolFields):
    display_name: Label
    display_name_field: AttributePath = "name"
    allowed_attributes: list[AttributePath] = Field(
        default_factory=list, max_length=32, repr=False, json_schema_extra={"uniqueItems": True},
    )
    workspace_ids: list[WorkspaceId] | None = Field(default=None, min_length=1)
    target_workspace_id: WorkspaceId | None = None
    provisioning_mode: ProvisioningMode = "linkOnly"
    show_login_button: bool = True
    session_lifetime_seconds: int | None = Field(default=None, gt=0, le=2**31 - 1)

    @model_validator(mode="after")
    def policy(self):
        if len(set(self.allowed_attributes)) != len(self.allowed_attributes):
            raise ValueError("Duplicate attribute")
        ids = self.workspace_ids or []
        if len(set(ids)) != len(ids) or (self.provisioning_mode == "linkOnly") != (self.target_workspace_id is None):
            raise ValueError("Invalid admission policy")
        if self.target_workspace_id is not None and self.target_workspace_id not in ids:
            raise ValueError("The target workspace must be in scope")
        return self

    def identity_source(self, provider_id, revision, owner):
        return IdentitySource(
            provider_id=provider_id, protocol=self.protocol, owner=owner, display_name=self.display_name,
            fingerprint=self.fingerprint, revision=revision, allowed_attributes=frozenset(self.allowed_attributes),
            session_lifetime_seconds=self.session_lifetime_seconds, logout_url=self.logout_url,
            workspace_ids=tuple(self.workspace_ids) if self.workspace_ids else None,
            provisioning_mode=self.provisioning_mode, target_workspace_id=self.target_workspace_id,
            show_login_button=self.show_login_button,
        )


class SignInProvider(SignInPolicy):
    provider_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")

    @property
    def revision(self):
        return configuration_digest(self.model_dump(mode="json", by_alias=True, exclude={"client_secret", "sp_private_key"}))

    @property
    def source(self):
        return self.identity_source(self.provider_id, self.revision, "deployment")


class Endpoints(ProtocolFields):
    logout_url: str | None = None

    @model_validator(mode="after")
    def validate_logout(self):
        if self.logout_url is not None:
            endpoint(self.logout_url)
        return self

    @property
    def fingerprint(self):
        return configuration_digest([self.protocol, *self.namespace()])

    def endpoints(self):
        public = PUBLIC_ENDPOINTS[self.protocol]
        return self.model_dump(by_alias=True, include=set(public.model_fields))


class OidcEndpoints(Endpoints):
    protocol: Literal["oidc"]
    issuer: str
    client_id: Label

    def namespace(self):
        return self.issuer, self.client_id


class OidcClient(OidcEndpoints):
    client_secret: SecretStr = Field(repr=False)
    trusted_origins: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_issuer(self):
        endpoint(self.issuer)
        if not self.client_secret.get_secret_value().strip():
            raise ValueError("Invalid OpenID Connect configuration")
        for origin in self.trusted_origins:
            if urlsplit(endpoint(origin)).path:
                raise ValueError("Expected an origin")
        return self


class OidcSettings(OidcEndpoints):
    token_endpoint_auth_method: Literal["client_secret_basic", "client_secret_post"] = "client_secret_basic"
    scope: str = Field(default="openid profile", pattern=r"^[^\x00-\x1f]+$")

    @field_validator("scope")
    @classmethod
    def require_openid(cls, value):
        if "openid" not in value.split():
            raise ValueError("Missing openid scope")
        return value


class OidcProvider(SignInProvider, OidcSettings, OidcClient):
    subject_field: Literal["sub"] = "sub"


class CasEndpoints(Endpoints):
    protocol: Literal["cas"]
    server_url: str

    @field_validator("server_url")
    @classmethod
    def validate_server(cls, value, info):
        endpoint(value, loopback=bool(info.context and info.context.get("loopback")))
        return value.rstrip("/") + "/"

    def namespace(self):
        return (self.server_url,)


class CasSettings(CasEndpoints):
    cas_version: Literal["2.0", "3.0"]


class CasProvider(SignInProvider, CasSettings):
    subject_field: Literal["user"] = "user"

    @model_validator(mode="after")
    def flat_attributes(self):
        if any("." in name for name in (self.display_name_field, *self.allowed_attributes)):
            raise ValueError("CAS attributes must be flat")
        return self


class SamlEndpoints(Endpoints):
    protocol: Literal["saml"]
    idp_entity_id: str = Field(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f]+$")
    sso_url: str
    slo_url: str | None = None

    def namespace(self):
        return (self.idp_entity_id,)


class SamlClient(SamlEndpoints):
    idp_certificates: list[str] = Field(min_length=1, max_length=2, repr=False)
    sp_certificate: str | None = Field(default=None, repr=False)
    sp_private_key: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_metadata(self):
        from .saml_adapter import validate_saml_keys

        endpoint(self.sso_url)
        if self.slo_url is not None:
            endpoint(self.slo_url)
        if not self.idp_entity_id.strip() or bool(self.sp_certificate) != bool(self.sp_private_key):
            raise ValueError("Invalid SAML configuration")
        validate_saml_keys(self)
        return self


class SamlProvider(SignInProvider, SamlClient):
    subject_field: Literal["nameId"] = "nameId"


PUBLIC_ENDPOINTS = {"cas": CasEndpoints, "oidc": OidcEndpoints, "saml": SamlEndpoints}
PROVIDERS = {"cas": CasProvider, "oidc": OidcProvider, "saml": SamlProvider}
