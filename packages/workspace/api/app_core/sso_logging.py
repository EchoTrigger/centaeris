"""Keep authorization codes and state out of ASGI access logs."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re


_oauth_transport = ContextVar("oauth_transport", default=False)


@contextmanager
def private_oauth_transport():
    token = _oauth_transport.set(True)
    try:
        yield
    finally:
        _oauth_transport.reset(token)


class OAuthTransportFilter(logging.Filter):
    def filter(self, record):
        return not _oauth_transport.get()


class OAuthCallbackFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            address, method, target, version, status = record.args
            if isinstance(target, str) and re.match(
                    r"^/api/(?:sso/[^/]+/(?:callback|logout)|scim/v2(?:/[^?]*)?)(?:\?|$)", target):
                record.args = (address, method, target.split("?", 1)[0], version, status)
        return True


def configure_oauth_logging():
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, OAuthCallbackFilter) for item in logger.filters):
        logger.addFilter(OAuthCallbackFilter())
    # Even debug HTTP records include URLs. Restrict suppression to the active OAuth call.
    for name in ("urllib3.connectionpool", "urllib3.util.retry", "authlib.integrations.base_client.sync_app"):
        transport = logging.getLogger(name)
        if not any(isinstance(item, OAuthTransportFilter) for item in transport.filters):
            transport.addFilter(OAuthTransportFilter())
    # Authlib's debug transport logs include PKCE verifiers and token responses.
    logging.getLogger("authlib").setLevel(logging.WARNING)
