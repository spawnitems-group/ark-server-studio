import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

import _core_helpers  # noqa: F401
from app import config_store as cs
from app import events, services
from app.web import router
from app.web import server as web
from app.web.router import ApiError, route

TOKEN = "test-token-123"


@route("GET", "/api/_test/boom")
def _boom(req):
    raise RuntimeError("kaputt")


@route("GET", "/api/_test/apierr")
def _apierr(req):
    raise ApiError(409, "busy", "error.busy", "Server is busy", sid="s1")


@route("POST", "/api/_test/echo")
def _echo(req):
    return {"got": req.json}


@route("GET", "/api/_test/items/{iid}")
def _item(req):
    return {"iid": req.params["iid"], "q": req.query}


class WebServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        webroot = cls.tmp / "web"
        (webroot / "js").mkdir(parents=True)
        (webroot / "index.html").write_text('<meta name="asm-token" content="__ASM_TOKEN__"><p>UI</p>', "utf-8")
        (webroot / "js" / "app.js").write_text("export const x = 1;\n" * 200, "utf-8")
        (webroot / ".secret.js").write_text("nope", "utf-8")
        (webroot / "data").mkdir()
        (webroot / "data" / "config.json").write_text("{}", "utf-8")
        assets = cls.tmp / "assets"
        (assets / "maps").mkdir(parents=True)
        (assets / "maps" / "island.webp").write_bytes(b"RIFF0000WEBP")
        (cls.tmp / "config.json").write_text("{}", "utf-8")       # outside the roots
        services.store = cs.ConfigStore(cls.tmp / "data" / "config.json")
        services.data_dir = cls.tmp / "data"
        web.load_api_modules()
        cls.srv = web.create_server(0, token=TOKEN, web_root=webroot, assets_root=assets, strict_port=True)
        cls.port = cls.srv.port
        cls.t = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, body=None, headers=None, host=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        c.close()
        return r, payload

    def api(self, method, path, body=None, extra=None):
        h = {"X-ASM-Token": TOKEN}
        if body is not None or method in web.MUTATING:
            h["Content-Type"] = "application/json"
        h.update(extra or {})
        return self.req(method, path, body, h)

    # ---------------------------------------------------------------- auth / csrf
    def test_ambiguous_request_headers_rejected(self):
        for key, value, status in (("Host", f"127.0.0.1:{self.port}", 403),
                                   ("Origin", f"http://127.0.0.1:{self.port}", 403),
                                   ("X-ASM-Token", TOKEN, 401)):
            with self.subTest(key=key):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                self.addCleanup(c.close)
                c.putrequest("GET", "/api/app")
                if key != "X-ASM-Token":
                    c.putheader("X-ASM-Token", TOKEN)
                if key != "Host":
                    c.putheader(key, value)
                c.putheader(key, value)
                c.endheaders()
                self.assertEqual(c.getresponse().status, status)

    def test_ping_without_token(self):
        r, b = self.req("GET", "/api/ping")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(b)["app_id"], "SpawnItemsArkServerStudio")
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(r.getheader("Cache-Control"), "no-store")

    def test_missing_or_wrong_token_401(self):
        r, b = self.req("GET", "/api/bootstrap")
        self.assertEqual(r.status, 401)
        self.assertEqual(json.loads(b)["error"]["code"], "unauthorized")
        r, _ = self.req("GET", "/api/bootstrap", headers={"X-ASM-Token": "wrong"})
        self.assertEqual(r.status, 401)
        r, _ = self.req("GET", f"/api/bootstrap?token={TOKEN}")   # query token only for SSE/downloads
        self.assertEqual(r.status, 401)

    def test_foreign_host_rejected(self):
        for host in ("evil.example:%d", "attacker.com", "127.0.0.1:1"):
            h = host % self.port if "%d" in host else host
            r, _ = self.req("GET", "/api/ping", host=h)
            self.assertIn(r.status, (403, 421), h)
            r, _ = self.req("GET", "/", host=h)
            self.assertIn(r.status, (403, 421), h)
        r, _ = self.req("GET", "/api/ping", host=f"localhost:{self.port}")
        self.assertEqual(r.status, 200)

    def test_csrf_text_plain_post_rejected(self):
        # classic CSRF: simple request without token
        r, _ = self.req("POST", "/api/quit", raw=b'{"x":1}', headers={"Content-Type": "text/plain",
                                                                      "Origin": "https://evil.example"})
        self.assertIn(r.status, (401, 403, 415))
        # even with the token, text/plain is refused
        r, b = self.req("POST", "/api/_test/echo", raw=b'{"x":1}',
                        headers={"Content-Type": "text/plain", "X-ASM-Token": TOKEN})
        self.assertEqual(r.status, 415)
        # foreign Origin with valid token and json
        r, _ = self.api("POST", "/api/_test/echo", {"x": 1}, extra={"Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        # own origin ok
        r, b = self.api("POST", "/api/_test/echo", {"x": 1}, extra={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((r.status, json.loads(b)), (200, {"got": {"x": 1}}))

    def test_options_preflight_not_permissive(self):
        r, _ = self.req("OPTIONS", "/api/_test/echo", headers={"Origin": "https://evil.example",
                                                               "Access-Control-Request-Method": "POST"})
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
        self.assertGreaterEqual(r.status, 400)

    # ---------------------------------------------------------------- errors
    def test_bad_json_400_json(self):
        r, b = self.req("POST", "/api/_test/echo", raw=b"{not json",
                        headers={"Content-Type": "application/json", "X-ASM-Token": TOKEN})
        self.assertEqual(r.status, 400)
        self.assertEqual(json.loads(b)["error"]["code"], "bad_json")

    def test_too_large_413(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", "/api/_test/echo", skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.port}")
        c.putheader("X-ASM-Token", TOKEN)
        c.putheader("Content-Type", "application/json")
        c.putheader("Content-Length", str(web.MAX_BODY + 1))
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 413)
        c.close()

    def test_handler_exception_500_json_with_id(self):
        r, b = self.api("GET", "/api/_test/boom")
        self.assertEqual(r.status, 500)
        err = json.loads(b)["error"]
        self.assertEqual(err["code"], "internal")
        self.assertTrue(err["params"]["id"])

    def test_api_error_and_404_405(self):
        r, b = self.api("GET", "/api/_test/apierr")
        self.assertEqual(r.status, 409)
        self.assertEqual(json.loads(b)["error"]["params"], {"sid": "s1"})
        r, _ = self.api("GET", "/api/does-not-exist")
        self.assertEqual(r.status, 404)
        r, _ = self.api("DELETE", "/api/_test/echo")
        self.assertEqual(r.status, 405)

    def test_params_and_query(self):
        r, b = self.api("GET", "/api/_test/items/abc?x=1&y=2")
        self.assertEqual(json.loads(b), {"iid": "abc", "q": {"x": "1", "y": "2"}})

    # ---------------------------------------------------------------- static
    def test_index_has_token_and_spa_fallback(self):
        for p in ("/", "/index.html", "/servers/s_1/settings"):
            r, b = self.req("GET", p)
            self.assertEqual(r.status, 200, p)
            self.assertIn(TOKEN.encode(), b)
            self.assertEqual(r.getheader("Cache-Control"), "no-store")

    def test_static_file_etag_gzip(self):
        r, b = self.req("GET", "/js/app.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader("Content-Type").startswith("text/javascript"))
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        etag = r.getheader("ETag")
        r, _ = self.req("GET", "/js/app.js", headers={"If-None-Match": etag})
        self.assertEqual(r.status, 304)
        r, b = self.req("GET", "/assets/maps/island.webp")
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "image/webp"))

    def test_traversal_and_private_files_404(self):
        for p in ("/data/config.json", "/../config.json", "/%2e%2e/config.json", "/js/../../config.json",
                  "/.secret.js", "/assets/../config.json", "/js/%2e%2e%2f%2e%2e%2fconfig.json",
                  "/..%5cconfig.json", "/config.json", "/assets/maps/x.exe"):
            r, b = self.req("GET", p)
            self.assertIn(r.status, (400, 404), p)
            self.assertNotIn(b"{}", b if r.status != 200 else b"")

    # ---------------------------------------------------------------- SSE
    def test_sse_delivers_event_and_resume(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(f"GET /api/events?token={TOKEN} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode())
        buf = b""
        while b": connected" not in buf:
            buf += s.recv(4096)
        self.assertIn(b"text/event-stream", buf)
        events.BUS.publish("toast", {"level": "info", "text": "hallo-sse"}, "s_test")
        deadline = time.time() + 5
        while b"hallo-sse" not in buf and time.time() < deadline:
            buf += s.recv(4096)
        s.close()
        self.assertIn(b"event: toast", buf)
        self.assertIn(b"hallo-sse", buf)
        # Last-Event-ID resume replays from the ring buffer
        last = events.BUS.since(0)[-1]["id"]
        events.BUS.publish("log", {"line": "missed-event"})
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((f"GET /api/events?token={TOKEN} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                   f"Last-Event-ID: {last}\r\n\r\n").encode())
        buf = b""
        deadline = time.time() + 5
        while b"missed-event" not in buf and time.time() < deadline:
            buf += s.recv(4096)
        s.close()
        self.assertIn(b"missed-event", buf)

    def test_sse_requires_token(self):
        r, _ = self.req("GET", "/api/events")
        self.assertEqual(r.status, 401)

    # ---------------------------------------------------------------- api_app
    def test_bootstrap_has_no_secrets(self):
        def fn(c):
            i = cs.new_install("/srv/ark")
            i["admin_password"] = "SuperGeheim123"
            c["installs"] = [i]
            s = cs.new_server("S", "TheIsland_WP", i["id"])
            s["server_password"] = "joinpw"
            c["servers"] = [s]
        services.store.update(fn)
        r, b = self.api("GET", "/api/bootstrap")
        self.assertEqual(r.status, 200)
        self.assertNotIn(b"SuperGeheim123", b)
        self.assertNotIn(b"joinpw", b)
        d = json.loads(b)
        for k in ("version", "sim", "app", "maps", "presets", "catalog_meta", "installs", "servers", "runtimes", "jobs"):
            self.assertIn(k, d)
        r, b = self.api("GET", "/api/export")
        self.assertIn("attachment", r.getheader("Content-Disposition"))
        self.assertNotIn(b"SuperGeheim123", b)
        r, b = self.api("GET", "/api/export?secrets=1")
        self.assertIn(b"SuperGeheim123", b)

    def test_app_put_and_system(self):
        r, b = self.api("PUT", "/api/app", {"lang": "de", "unknown": 1})
        self.assertEqual((r.status, json.loads(b)["lang"]), (200, "de"))
        r, b = self.api("PUT", "/api/app", {"lang": "xx"})
        self.assertEqual(r.status, 422)
        r, b = self.api("GET", "/api/system")
        d = json.loads(b)
        self.assertGreater(d["ram_total_mb"], 0)
        self.assertIn("disks", d)

    def test_open_url_allow_list(self):
        from app import api_app
        self.assertTrue(api_app.url_allowed("https://ko-fi.com/spawnitems"))
        self.assertTrue(api_app.url_allowed("https://gitlab.com/spawnitems-group/arkserver-studio/-/releases"))
        self.assertTrue(api_app.url_allowed("https://ark.wiki.gg/wiki/Server_configuration"))
        for bad in ("http://ko-fi.com/spawnitems", "https://ko-fi.com/other", "https://gitlab.com/evil",
                    "https://spawnitems-group.gitlab.io.evil.com/", "https://user@ark.wiki.gg/",
                    "javascript:alert(1)", "file:///C:/Windows", "https://ark.wiki.gg:8443/",
                    "https://ark.wiki.gg:invalid/", "https://ark.wiki.gg:65536/"):
            self.assertFalse(api_app.url_allowed(bad), bad)
        r, _ = self.api("POST", "/api/open-url", {"url": "https://evil.example"})
        self.assertEqual(r.status, 403)

    def test_import_endpoint_v1(self):
        from _core_helpers import V1_FALLBACK
        r, b = self.api("POST", "/api/import", {"config": V1_FALLBACK, "dry_run": True})
        self.assertEqual(r.status, 200, b)
        self.assertEqual(json.loads(b)["format"], "v1")
        r, b = self.api("POST", "/api/import", {"hello": "world"})
        self.assertEqual(r.status, 422)


if __name__ == "__main__":
    unittest.main()
