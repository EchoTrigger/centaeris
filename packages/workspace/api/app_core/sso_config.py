"""Deployment-owned OAuth client configuration; no account policy lives here."""
import hashlib
import json
from urllib.parse import urlsplit

from django.conf import settings
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic.alias_generators import to_camel

from .identity_contract import IdentitySource, SsoRejected


class OAuthProvider(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", strict=True, frozen=True, validate_by_name=False)
    provider_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    display_name: str = Field(min_length=1, max_length=160)
    client_id: str = Field(min_length=1)
    client_secret: SecretStr
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str = ""
    subject_field: str
    display_name_field: str = "name"
    token_endpoint_auth_method: str = "client_secret_basic"
    session_lifetime_seconds: int | None = Field(default=None, gt=0, le=2**31 - 1)
    logout_url: str | None = Field(default=None, repr=False)

    @property
    def source(self):
        return IdentitySource(
            provider_id=self.provider_id, display_name=self.display_name, protocol="oauth2",
            owner="deployment", fingerprint=self.fingerprint, revision=self.revision,
            session_lifetime_seconds=self.session_lifetime_seconds, logout_url=self.logout_url,
        )

    @property
    def fingerprint(self):
        # Labels and secret rotation do not change the external identity namespace.
        registration = [self.client_id, self.authorize_url, self.token_url, self.userinfo_url, self.subject_field]
        return hashlib.sha256(json.dumps(registration, separators=(",", ":")).encode()).hexdigest()

    @property
    def revision(self):
        # Include the provider ID so identical deployments have independent histories.
        configuration = ["oauth2", self.provider_id, self.fingerprint, self.display_name,
                         self.scope, self.display_name_field, self.token_endpoint_auth_method]
        if self.session_lifetime_seconds is not None or self.logout_url is not None:
            configuration.extend((self.session_lifetime_seconds, self.logout_url))
        return hashlib.sha256(json.dumps(configuration, separators=(",", ":")).encode()).hexdigest()


def validate_providers(values, *, allow_insecure_http=False):
    try:
        if not isinstance(values, (list, tuple)):
            raise ValueError
        providers = tuple(OAuthProvider.model_validate(value) for value in values)
        if len({p.provider_id for p in providers}) != len(providers):
            raise ValueError
        for provider in providers:
            if (not provider.display_name.strip() or not provider.client_secret.get_secret_value()
                    or provider.token_endpoint_auth_method not in {"client_secret_basic", "client_secret_post"}
                    or "openid" in provider.scope.split()):
                raise ValueError
            for field in [provider.subject_field, provider.display_name_field]:
                if not field or any(not part for part in field.split(".")):
                    raise ValueError
            if provider.logout_url is not None:
                # Redirect only to a fixed, credential-free HTTPS endpoint, even in debug mode.
                target = urlsplit(provider.logout_url)
                if (target.scheme != "https" or not target.hostname or target.username is not None
                        or target.password is not None or target.query or target.fragment
                        or "\\" in provider.logout_url or any(ord(c) <= 32 for c in provider.logout_url)):
                    raise ValueError
                _ = target.port
            for value in [provider.authorize_url, provider.token_url, provider.userinfo_url]:
                parsed = urlsplit(value)
                if (parsed.scheme not in ({"https", "http"} if allow_insecure_http else {"https"})
                        or not parsed.hostname or parsed.username or parsed.password or parsed.fragment):
                    raise ValueError
                _ = parsed.port
        return providers
    except (ValueError, TypeError):
        # Validation errors must never include the input object or client secret.
        raise RuntimeError("Invalid OAuth provider configuration") from None


def parse_providers(value, *, allow_insecure_http=False):
    try:
        values = json.loads(value)
    except (ValueError, TypeError):
        raise RuntimeError("Invalid OAuth provider configuration") from None
    return validate_providers(values, allow_insecure_http=allow_insecure_http)


def providers():
    return validate_providers(getattr(settings, "SSO_PROVIDERS", ()),
        allow_insecure_http=settings.DEBUG and getattr(settings, "SSO_ALLOW_INSECURE_HTTP", False))


def provider_for(provider_id):
    provider = next((p for p in providers() if p.provider_id == provider_id), None)
    if provider is None:
        raise SsoRejected("sso_provider_unavailable", 404)
    return provider
