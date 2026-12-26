"""Authlib OAuth authorization code flow. The profile stays inside this adapter."""
from authlib.integrations.django_client import OAuth
from django.conf import settings

from .identity_contract import SsoRejected, VerifiedIdentity
from .sso_logging import private_oauth_transport


def profile_value(profile, field):
    for part in field.split("."):
        if not isinstance(profile, dict) or part not in profile:
            return None
        profile = profile[part]
    return profile


def verified_profile(provider, profile):
    raw_subject = profile_value(profile, provider.subject_field)
    if isinstance(raw_subject, bool) or not isinstance(raw_subject, (str, int)):
        raise SsoRejected("sso_profile_invalid")
    subject = str(raw_subject)
    name = profile_value(profile, provider.display_name_field)
    name = name[:150] if isinstance(name, str) else ""
    if not subject.strip() or len(subject) > 255 or "\x00" in subject or "\x00" in name:
        raise SsoRejected("sso_profile_invalid")
    # OAuth only maps the configured subject and label. No other claims or session IDs are trusted.
    return VerifiedIdentity(
        provider_id=provider.provider_id, subject=subject, display_name=name,
        capabilities=frozenset({"login", "link"}),
    )


class OAuthAdapter:
    def __init__(self, provider):
        self.provider = provider
        self.client = OAuth().register(
            provider.provider_id, client_id=provider.client_id,
            client_secret=provider.client_secret.get_secret_value(), authorize_url=provider.authorize_url,
            access_token_url=provider.token_url, client_kwargs={
                "scope": provider.scope, "code_challenge_method": "S256",
                "token_endpoint_auth_method": provider.token_endpoint_auth_method, "timeout": 10,
            })

    @private_oauth_transport()
    def authorize(self, request, state):
        response = self.client.authorize_redirect(
            request, settings.WEB_ORIGIN + f"/api/sso/{self.provider.provider_id}/callback", state=state)
        return response["Location"]

    @private_oauth_transport()
    def verify(self, request):
        if request.GET.get("error"):
            code = "sso_cancelled" if request.GET.get("error") == "access_denied" else "sso_authorization_failed"
            raise SsoRejected(code)
        if len(request.GET.getlist("code")) != 1 or not request.GET["code"]:
            raise SsoRejected("sso_state_invalid")
        token = self.client.authorize_access_token(request)
        result = self.client.get(self.provider.userinfo_url, token=token)
        result.raise_for_status()
        return verified_profile(self.provider, result.json())

    def discard(self, request):
        self.client.framework.clear_state_data(request.session, request.GET["state"])
