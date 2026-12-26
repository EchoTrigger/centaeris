"""Temporary loopback authorization server shared by HTTP and migration tests."""
from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import threading
from unittest.mock import patch


@contextmanager
def oauth_server(provider_id="test-oauth", *, userinfo=None, require_post_auth=False, tls_context=None):
    path = Path(__file__).resolve().parents[4] / "scripts/workspace/oauth_test_provider.py"
    spec = importlib.util.spec_from_file_location("oauth_fixture", path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)

    class ProtocolHandler(fixture.OAuthTestHandler):
        def do_POST(self):
            if require_post_auth and "Authorization" in self.headers:
                return self.respond(401, {"error": "invalid_client"})
            return super().do_POST()

        def respond(self, status, value):
            if userinfo and self.path == "/userinfo" and status == 200:
                value = userinfo(value)
            return super().respond(status, value)

    with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost,testserver"}), fixture.OAuthTestServer(
        ("127.0.0.1", 0), client_id="centaeris-test-client", client_secret="synthetic-test-only-secret",
        redirect_uri=f"http://testserver/api/sso/{provider_id}/callback",
    ) as server:
        if tls_context:
            server.socket = tls_context.wrap_socket(server.socket, server_side=True)
        server.RequestHandlerClass = ProtocolHandler
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def oauth_configuration(server, provider_id="test-oauth", **overrides):
    origin = f"http://127.0.0.1:{server.server_port}"
    return {
        "providerId": provider_id, "displayName": "Test OAuth", "clientId": server.client_id,
        "clientSecret": server.client_secret, "authorizeUrl": origin + "/authorize",
        "tokenUrl": origin + "/token", "userinfoUrl": origin + "/userinfo", "scope": "profile",
        "subjectField": "sub", "displayNameField": "name", "tokenEndpointAuthMethod": "client_secret_basic",
        **overrides,
    }
