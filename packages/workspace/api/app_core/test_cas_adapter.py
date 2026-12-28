from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

from django.test import RequestFactory, SimpleTestCase, override_settings

from .cas_adapter import CasAdapter, probe_cas
from .identity_contract import SsoRejected
from .protocol_config import CasProvider


_SUCCESS = """<?xml version="1.0" encoding="UTF-8"?>
<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">
  <cas:authenticationSuccess>
    <cas:user>campus-42</cas:user>
    <cas:attributes>
      <cas:displayName>王老师</cas:displayName>
      <cas:groups>教师</cas:groups>
      <cas:groups>理科</cas:groups>
      <cas:private>private-marker</cas:private>
    </cas:attributes>
  </cas:authenticationSuccess>
</cas:serviceResponse>"""
_FAILURE = b"""<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">
<cas:authenticationFailure code="INVALID_TICKET">private-error</cas:authenticationFailure>
</cas:serviceResponse>"""


class _Server(ThreadingHTTPServer):
    def issue(self, service):
        ticket = "ST-" + secrets.token_urlsafe()
        self.tickets[ticket] = service
        return ticket


class _Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.server.calls.append(("HEAD", self.path, dict(self.headers)))
        self.send_response(self.server.status)
        self.end_headers()

    def do_GET(self):
        self.server.calls.append(("GET", self.path, dict(self.headers)))
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        valid = (url.path in {"/cas/serviceValidate", "/cas/p3/serviceValidate"}
                 and params.get("service") == [self.server.tickets.pop(params["ticket"][0], None)])
        self.send_response(self.server.status)
        if self.server.status == 302:
            self.send_header("Location", "/unexpected")
        self.send_header("Content-Type", "text/xml")
        if self.server.encoding:
            self.send_header("Content-Encoding", self.server.encoding)
        self.end_headers()
        self.wfile.write(self.server.body if valid else _FAILURE)

    def log_message(self, *args):
        pass


@contextmanager
def cas_server():
    with _Server(("127.0.0.1", 0), _Handler) as server:
        server.server_url = f"http://127.0.0.1:{server.server_port}/cas/"
        server.tickets = {}
        server.calls = []
        server.status = 200
        server.encoding = ""
        server.body = _SUCCESS.encode()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@override_settings(WEB_ORIGIN="https://workspace.example.test")
class CasAdapterTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = cls.enterClassContext(cas_server())

    def setUp(self):
        self.server.calls.clear()
        self.server.status = 200
        self.server.body = _SUCCESS.encode()
        self.server.encoding = ""
        self.factory = RequestFactory()
        self.state = secrets.token_urlsafe(32)
        self.service = "https://workspace.example.test/api/sso/campus/callback?state=" + self.state

    def provider(self, version="3.0"):
        return CasProvider.model_validate({
            "providerId": "campus", "displayName": "Campus", "casVersion": version, "protocol": "cas",
            "serverUrl": self.server.server_url.rstrip("/"), "displayNameField": "displayName",
            "allowedAttributes": ["groups"],
        }, context={"loopback": True})

    def callback(self):
        return self.factory.get("/", {"ticket": self.server.issue(self.service), "state": self.state})

    def test_login_and_validation_bind_same_service_and_return_private_identity(self):
        for version, endpoint in (("2.0", "/cas/serviceValidate"), ("3.0", "/cas/p3/serviceValidate")):
            with self.subTest(version=version):
                adapter = CasAdapter(self.provider(version))
                login = adapter.authorize(self.factory.get("/", HTTP_HOST="other.invalid"), self.state)
                self.assertEqual(login.split("?")[0], self.server.server_url + "login")
                self.assertEqual(parse_qs(urlsplit(login).query), {"service": [self.service]})
                request = self.callback()
                with self.assertNoLogs("cas", level="DEBUG"), self.assertNoLogs("urllib3", level="DEBUG"):
                    identity = adapter.verify(request)
                adapter.discard(request)
                _, target, headers = self.server.calls[-1]
                self.assertEqual(urlsplit(target).path, endpoint)
                self.assertEqual(parse_qs(urlsplit(target).query), {
                    "ticket": [request.GET["ticket"]], "service": [self.service],
                })
                self.assertNotIn("Cookie", headers)
                self.assertNotIn("Authorization", headers)
                self.assertEqual(identity.upstream_session_id, request.GET["ticket"])
                self.assertNotIn(request.GET["ticket"], repr(identity))
                self.assertEqual(identity.subject, "campus-42")
                self.assertEqual(identity.display_name, "王老师")
                self.assertEqual(identity.attributes, (("groups", ("教师", "理科")),))

    def test_mismatched_state_and_ticket_replay_fail(self):
        adapter = CasAdapter(self.provider())
        request = self.callback()
        adapter.verify(request)
        mismatch = self.factory.get("/", {"state": secrets.token_urlsafe(), "ticket": self.server.issue(self.service)})
        for callback in (request, mismatch):
            with self.assertRaises(SsoRejected) as error:
                adapter.verify(callback)
            self.assertEqual(error.exception.code, "sso_authorization_failed")
            self.assertNotIn("private-error", str(error.exception))

    def test_invalid_callback_does_not_contact_cas(self):
        for query in (
            {"ticket": ["ST-a", "ST-b"]}, {"state": ["a", "b"]}, {"ticket": ""}, {"ticket": "PT-a"},
            {"ticket": "ST-a\r\n"}, {"ticket": "ST-" + "a" * 2046}, {"service": "wrong"}, {"state": ""},
            {"state": "a&other=1"}, {"state": "s" * 513}, {"logoutRequest": "<logout/>"},
        ):
            with self.subTest(query=list(query)), self.assertRaises(SsoRejected) as error:
                request = self.factory.get("/", {"state": self.state, "ticket": "ST-a", **query})
                CasAdapter(self.provider()).verify(request)
            self.assertEqual(error.exception.code, "sso_state_invalid")
        for request in (self.factory.get("/?ticket=ST-a"), self.factory.get("/?state=a"),
                        self.factory.post("/?state=a&ticket=ST-a")):
            with self.assertRaises(SsoRejected):
                CasAdapter(self.provider()).verify(request)
        self.assertEqual(self.server.calls, [])

    def test_attributes_cannot_override_subject_or_hide_invalid_multivalue(self):
        self.server.body = _SUCCESS.replace("<cas:private>", "<cas:user>shadow</cas:user><cas:private>").replace(
            "理科", " ").encode()
        identity = CasAdapter(self.provider()).verify(self.callback())
        self.assertEqual(identity.subject, "campus-42")
        self.assertEqual(identity.invalid_attributes, {"groups"})
        self.assertEqual(identity.attributes, ())

    def test_rejects_ambiguous_malformed_and_oversized_envelopes(self):
        for body in (
            _SUCCESS.replace("www.yale.edu", "wrong.invalid"),
            _SUCCESS.replace("<cas:user>", "<cas:user>x</cas:user><cas:user>"),
            _SUCCESS.replace("<cas:authenticationSuccess>", "<cas:authenticationFailure/><cas:authenticationSuccess>"),
            _SUCCESS.replace("<cas:attributes>", "<cas:attributes/><cas:attributes>"),
            _SUCCESS.replace("campus-42", "<cas:user>nested</cas:user>"),
            _SUCCESS.replace("cas:groups", "groups"),
            _SUCCESS.replace("教师", "<cas:nested>nested</cas:nested>"),
            _SUCCESS.replace("authenticationSuccess", "fakeauthenticationSuccess"),
            _SUCCESS.replace("<cas:serviceResponse ", "<!DOCTYPE root><cas:serviceResponse "),
            _SUCCESS.replace("private-marker", "x" * 65536),
            "<cas:serviceResponse>", "",
        ):
            self.server.body = body.encode()
            with self.subTest(prefix=body[:80]), self.assertRaises(SsoRejected) as error:
                CasAdapter(self.provider()).verify(self.callback())
            self.assertEqual(error.exception.code, "sso_authorization_failed")

    def test_rejects_error_status_redirect_and_compressed_body(self):
        for status, encoding in ((500, ""), (302, ""), (200, "gzip")):
            self.server.status = status
            self.server.encoding = encoding
            with self.assertRaises(SsoRejected):
                CasAdapter(self.provider()).verify(self.callback())
        self.assertEqual(len(self.server.calls), 3)

    def test_probe_only_contacts_configured_endpoints(self):
        probe_cas(self.provider())
        self.assertEqual([(method, path) for method, path, _ in self.server.calls],
                         [("HEAD", "/cas/login"), ("HEAD", "/cas/p3/serviceValidate")])
        self.server.status = 302
        with self.assertRaises(SsoRejected) as error:
            probe_cas(self.provider())
        self.assertEqual(error.exception.code, "identity_provider_connection_failed")
        self.assertEqual(error.exception.status, 502)
        self.assertEqual(len(self.server.calls), 3)
