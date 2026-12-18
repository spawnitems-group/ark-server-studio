"""Local HTTP server: UI static files + JSON API + SSE (CORE).

Security model (audit C1/C2, M5):
* Binds 127.0.0.1 only. Windows: ``SO_EXCLUSIVEADDRUSE`` and *no* SO_REUSEADDR (no port sharing).
* Every request: Host header must be ``127.0.0.1:<port>`` / ``localhost:<port>`` / ``[::1]:<port>``
  (DNS-rebinding guard) → else 403.
* ``/api/*`` (except ``/api/ping``): per-start random token in ``X-ASM-Token`` → else 401. ``?token=`` is
  accepted only for SSE (``/api/events``) and GET downloads (``…/download``, ``/api/export``).
  If an ``Origin`` header is present it must be our own origin → else 403.
  POST/PUT/PATCH/DELETE need ``Content-Type: application/json`` (forces a CORS preflight that we never
  answer permissively) → else 415. Bodies are size-limited (10 MB, ``/api/import`` 50 MB) → 413.
* Static files only from the bundle's ``web/`` and ``assets/`` folders, allow-listed extensions,
  strict segment whitelist (no dot files, no ``..``), resolved path must stay inside the root.
* Security headers on every response (CSP, X-Frame-Options DENY, nosniff, no-referrer); API responses
  are ``Cache-Control: no-store``.
* Errors are always JSON for the API: ApiError → its status; ConfigError → 422; anything else → 500 with an
  error id that is also in the log (with traceback). Nothing is ever written to stdout/stderr.
"""
from __future__ import annotations

import gzip
import hmac
import http.server
import importlib
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
import traceback
import urllib.parse
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional

from .. import events
from ..util import file_etag, json_dumps
from . import router
from .router import ApiError, Request, Response

_log = logging.getLogger(__name__)
_access = logging.getLogger(__name__ + ".access")
IS_WINDOWS = os.name == "nt"

DEFAULT_PORT = 8501
FALLBACK_PORTS = list(range(8502, 8511))
MAX_BODY = 10 * 1024 * 1024
MAX_BODY_LARGE = 50 * 1024 * 1024
LARGE_BODY_PATHS = ("/api/import",)
SSE_HEARTBEAT_S = 15.0
MAX_SSE_CLIENTS = 24
TOKEN_HEADER = "X-ASM-Token"
TOKEN_PLACEHOLDER = "__ASM_TOKEN__"

CSP = ("default-src 'self'; img-src 'self' data: https://media.forgecdn.net https://*.forgecdn.net; "
       "connect-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}

# explicit MIME map: never trust the Windows registry (it maps .js to text/plain on some systems,
# which breaks ES modules under nosniff)
MIME = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8", ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".ico": "image/x-icon", ".avif": "image/avif",
    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
}
COMPRESSIBLE = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".map", ".svg", ".txt", ".md", ".webmanifest"}
_SEGMENT_RX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}")
MUTATING = ("POST", "PUT", "PATCH", "DELETE")
# defence in depth: never serve anything that looks like user data, even if it ends up in web/
_DENY_NAME_RX = re.compile(r"^(config|instance|settings\.local)([.-].*)?\.json$|\.(bak|tmp|corrupt)$", re.I)


class _GzipCache:
    """Tiny LRU for gzip-compressed static files keyed by (path, mtime_ns, size)."""

    def __init__(self, max_items: int = 128):
        self._d: dict[tuple, bytes] = {}
        self._lock = threading.Lock()
        self._max = max_items

    def get(self, key: tuple, raw: bytes) -> bytes:
        with self._lock:
            v = self._d.pop(key, None)
            if v is not None:
                self._d[key] = v
                return v
        v = gzip.compress(raw, compresslevel=6, mtime=0)
        with self._lock:
            self._d[key] = v
            while len(self._d) > self._max:
                self._d.pop(next(iter(self._d)))
        return v


class AppHTTPServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer bound to loopback with exclusive port ownership and app state."""

    daemon_threads = True
    allow_reuse_address = not IS_WINDOWS     # Linux: only TIME_WAIT reuse; Windows: would allow port sharing
    request_queue_size = 64

    def __init__(self, addr: tuple[str, int], token: str, web_root: Path, assets_root: Path,
                 sim: bool = False):
        self.token = token
        self.web_root = Path(web_root)
        self.assets_root = Path(assets_root)
        self.sim = sim
        self.shutting_down = threading.Event()
        self.sse_clients = 0
        self._sse_lock = threading.Lock()
        self.gzip_cache = _GzipCache()
        self.extra_hosts: set[str] = set()      # LAN mode (phase 2) hook
        super().__init__(addr, RequestHandler)

    def server_bind(self) -> None:
        if IS_WINDOWS:
            excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
            self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        super().server_bind()

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def allowed_hosts(self) -> set[str]:
        p = self.port
        return {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}"} | self.extra_hosts

    def origin_ok(self, origin: str) -> bool:
        return origin in {f"http://{h}" for h in self.allowed_hosts()}

    def handle_error(self, request: Any, client_address: Any) -> None:  # never print to stderr
        _log.debug("connection error from %s", client_address, exc_info=True)

    def shutdown(self) -> None:
        self.shutting_down.set()
        super().shutdown()


def create_server(port: Optional[int] = DEFAULT_PORT, token: Optional[str] = None,
                  web_root: Optional[Path] = None, assets_root: Optional[Path] = None,
                  host: str = "127.0.0.1", sim: bool = False, strict_port: bool = False) -> AppHTTPServer:
    """Bind `port`, then 8501, 8502–8510, then an OS-assigned port (unless `strict_port`).

    Binding directly (instead of probe-then-bind) avoids races. WinError 10013 (Hyper-V/WSL excluded
    port range) and 10048/98 (in use) just move on to the next candidate.
    """
    from ..paths import resource
    token = token or secrets.token_urlsafe(32)
    web_root = Path(web_root) if web_root else resource("web")
    assets_root = Path(assets_root) if assets_root else resource("assets")
    cands: list[int] = []
    if port is not None:
        cands.append(int(port))
    if not strict_port:
        for p in [DEFAULT_PORT] + FALLBACK_PORTS + [0]:
            if p not in cands:
                cands.append(p)
    last: Optional[OSError] = None
    for p in cands:
        try:
            srv = AppHTTPServer((host, p), token, web_root, assets_root, sim=sim)
            if p and p != port:
                _log.info("port %s unavailable – using %s", port, srv.port)
            return srv
        except OSError as e:
            last = e
            _log.debug("cannot bind %s:%s (%s)", host, p, e)
    raise OSError(f"no free local port found: {last}")


_modules_loaded = False
_modules_lock = threading.Lock()
LOADED_API_MODULES: list[str] = []
FAILED_API_MODULES: dict[str, str] = {}


def load_api_modules() -> None:
    """Import every module in router.API_MODULES (registers routes). Failures are logged, never fatal."""
    global _modules_loaded
    with _modules_lock:
        if _modules_loaded:
            return
        pkg = __package__.rsplit(".", 1)[0]     # "app"
        for name in router.API_MODULES:
            err: Optional[str] = None
            for mod in (f"{pkg}.{name}", f"{pkg}.web.{name}"):
                try:
                    importlib.import_module(mod)
                    LOADED_API_MODULES.append(name)
                    err = None
                    break
                except ModuleNotFoundError as e:
                    if e.name not in (mod, mod.rsplit(".", 1)[0]):
                        err = f"{type(e).__name__}: {e}"
                        _log.exception("API module %s failed to import", mod)
                        break
                    err = "module not found"
                except Exception as e:  # noqa: BLE001
                    err = f"{type(e).__name__}: {e}"
                    _log.exception("API module %s failed to import", mod)
                    break
            if err:
                FAILED_API_MODULES[name] = err
                if err == "module not found":
                    _log.warning("API module %s not present – its endpoints are unavailable", name)
                else:
                    events.toast("error", "toast.module_failed", f"Part of the app failed to load: {name}",
                                 module=name)
        _modules_loaded = True


def file_response(path: os.PathLike | str, download_name: Optional[str] = None,
                  content_type: Optional[str] = None) -> Response:
    """Response streaming a file; with `download_name` the browser saves it (Content-Disposition)."""
    p = Path(path)
    headers: dict[str, str] = {}
    if download_name:
        ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", download_name) or "download"
        headers["Content-Disposition"] = (f'attachment; filename="{ascii_name}"; '
                                          f"filename*=UTF-8''{urllib.parse.quote(download_name)}")
    ctype = content_type or MIME.get(p.suffix.lower(), "application/octet-stream")
    return Response(status=200, content_type=ctype, headers=headers, file_path=str(p))


def json_download(obj: Any, download_name: str) -> Response:
    """JSON payload delivered as a file download."""
    body = json_dumps(obj, pretty=True).encode("utf-8")
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", download_name)
    return Response(status=200, body=body, content_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{ascii_name}"'})


class RequestHandler(http.server.BaseHTTPRequestHandler):
    """Dispatches to static files, SSE and router handlers. One instance per request."""

    server: AppHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "ASM"
    sys_version = ""
    timeout = 60                       # idle keep-alive connections free their thread

    # ------------------------------------------------------------------ logging (never stderr)
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _access.debug("%s %s", self.address_string(), format % args)

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        _access.debug("%s %s", self.address_string(), format % args)

    # ------------------------------------------------------------------ verbs
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        # never answer CORS preflights permissively
        self._dispatch("OPTIONS")

    # ------------------------------------------------------------------ low-level send helpers
    def _headers_common(self, api: bool) -> None:
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        if api:
            self.send_header("Cache-Control", "no-store")

    def _send(self, status: int, body: bytes, ctype: str, api: bool = True,
              extra: Optional[dict] = None, head: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._headers_common(api)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if not head and body:
            self.wfile.write(body)

    def _json(self, status: int, obj: Any, extra: Optional[dict] = None) -> None:
        self._send(status, json_dumps(obj).encode("utf-8"), "application/json; charset=utf-8", True, extra,
                   head=self.command == "HEAD")

    def _error(self, status: int, code: str, message: str, api: bool = True, **params: Any) -> None:
        if api:
            self._json(status, ApiError(status, code, f"error.{code}", message, **params).to_dict())
        else:
            self._send(status, f"{status} {message}\n".encode("utf-8"), "text/plain; charset=utf-8", False,
                       head=self.command == "HEAD")

    # ------------------------------------------------------------------ main dispatch
    def _dispatch(self, method: str) -> None:
        t0 = time.monotonic()
        try:
            self._dispatch_inner(method)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            self.close_connection = True
        except Exception:  # last resort – must never escape into socketserver (prints to stderr)
            eid = secrets.token_hex(4)
            _log.error("unhandled error %s in %s %s\n%s", eid, method, self.path, traceback.format_exc())
            self.close_connection = True
            try:
                self._error(500, "internal", "Internal error", True, id=eid)
            except Exception:
                pass
        finally:
            _access.debug("%s %s %.1f ms", method, self.path[:200], (time.monotonic() - t0) * 1000)

    def _dispatch_inner(self, method: str) -> None:
        raw_path = self.path
        if not raw_path.startswith("/") or "\x00" in raw_path or len(raw_path) > 8192:
            self.close_connection = True
            return self._error(400, "bad_request", "Bad request", api=False)
        split = urllib.parse.urlsplit(raw_path)
        try:
            path = urllib.parse.unquote(split.path, errors="strict")
        except UnicodeDecodeError:
            return self._error(400, "bad_request", "Bad path encoding", api=split.path.startswith("/api/"))
        is_api = path == "/api" or path.startswith("/api/")

        host = (self.headers.get("Host") or "").strip().lower()
        if len(self.headers.get_all("Host", [])) != 1 or host not in self.server.allowed_hosts():
            _log.warning("rejected request with foreign Host header %r", host[:100])
            self.close_connection = True
            return self._error(403, "forbidden_host", "Forbidden host", api=is_api)

        if method == "OPTIONS":
            return self._error(405, "method_not_allowed", "Method not allowed", api=is_api)

        if is_api:
            return self._handle_api(method, path, split.query)
        if method not in ("GET", "HEAD"):
            return self._error(405, "method_not_allowed", "Method not allowed", api=False)
        return self._handle_static(path)

    # ------------------------------------------------------------------ API
    def _token_ok(self, query: dict) -> bool:
        tok = self.headers.get(TOKEN_HEADER) or ""
        if not tok and self._query_token_allowed:
            tok = query.get("token", "")
        return bool(tok) and hmac.compare_digest(tok.encode("utf-8", "replace"),
                                                 self.server.token.encode("utf-8"))

    _sse_path = False
    _query_token_allowed = False

    def _handle_api(self, method: str, path: str, query_string: str) -> None:
        q = urllib.parse.parse_qs(query_string, keep_blank_values=True)
        query = {k: v[0] for k, v in q.items()}
        norm = path.rstrip("/") or "/"
        self._sse_path = norm == "/api/events"
        # ?token= only where the browser cannot set headers: EventSource and plain download links
        self._query_token_allowed = self._sse_path or (
            method in ("GET", "HEAD") and (norm.endswith("/download") or norm == "/api/export"))

        origin = self.headers.get("Origin")
        if origin is not None and (len(self.headers.get_all("Origin")) != 1 or not self.server.origin_ok(origin.strip())):
            self.close_connection = True
            _log.warning("rejected API request from foreign origin %r", origin[:100])
            return self._error(403, "forbidden_origin", "Cross-origin requests are not allowed")

        if norm != "/api/ping" and (len(self.headers.get_all(TOKEN_HEADER, [])) > 1 or not self._token_ok(query)):
            self.close_connection = True
            return self._error(401, "unauthorized", "Missing or invalid token")

        # body
        raw = b""
        body: Any = {}
        if method in MUTATING:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self.close_connection = True
                return self._error(415, "unsupported_media_type", "Content-Type must be application/json")
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                return self._error(411, "length_required", "Chunked bodies are not supported")
            cl = self.headers.get("Content-Length")
            try:
                length = int(cl) if cl is not None else 0
            except ValueError:
                length = -1
            if length < 0:
                self.close_connection = True
                return self._error(400, "bad_request", "Invalid Content-Length")
            limit = MAX_BODY_LARGE if norm in LARGE_BODY_PATHS else MAX_BODY
            if length > limit:
                self.close_connection = True
                return self._error(413, "too_large", "Request body too large", limit_mb=limit // (1024 * 1024))
            raw = self.rfile.read(length) if length else b""
            if len(raw) != length:
                self.close_connection = True
                return
            if raw.strip():
                try:
                    body = json.loads(raw.decode("utf-8-sig"))
                except (ValueError, UnicodeDecodeError) as e:
                    return self._error(400, "bad_json", f"Invalid JSON: {e}")
        elif method in ("GET", "HEAD") and self.headers.get("Content-Length") not in (None, "0"):
            # drain small bodies on GET to keep the connection usable
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 65536)
                if n > 0:
                    self.rfile.read(n)
            except ValueError:
                self.close_connection = True

        if self._sse_path and method == "GET":
            return self._sse(query)

        handler, params, exists = router.match("GET" if method == "HEAD" else method, norm)
        if handler is None:
            if exists:
                return self._error(405, "method_not_allowed", "Method not allowed")
            return self._error(404, "not_found", "Unknown API endpoint", path=norm)
        req = Request(method=method, path=norm, params=params, query=query, json=body, raw=raw,
                      headers=self.headers, handler=self)
        try:
            result = handler(req)
        except ApiError as e:
            return self._json(e.status, e.to_dict())
        except Exception as e:  # noqa: BLE001
            from ..config_store import ConfigError
            if isinstance(e, ConfigError):
                return self._json(422, {"error": {"code": "invalid_config", "key": "error.invalid_config",
                                                  "message": str(e), "params": {"errors": e.errors}}})
            if isinstance(e, KeyError):
                return self._error(404, "not_found", f"Not found: {e}", item=str(e).strip("'"))
            eid = secrets.token_hex(4)
            _log.error("API error %s in %s %s\n%s", eid, method, norm, traceback.format_exc())
            return self._error(500, "internal", f"Internal error ({type(e).__name__}) – see log, id {eid}", id=eid)
        if isinstance(result, Response):
            return self._send_response_obj(result)
        if result is None:
            result = {"ok": True}
        self._json(200, result)

    def _send_response_obj(self, r: Response) -> None:
        head = self.command == "HEAD"
        if not r.file_path:
            return self._send(r.status, r.body or b"", r.content_type, True, r.headers, head=head)
        p = Path(r.file_path)
        try:
            f = open(p, "rb")
        except OSError:
            return self._error(404, "not_found", "File not found")
        with f:
            size = os.fstat(f.fileno()).st_size
            self.send_response(r.status)
            self.send_header("Content-Type", r.content_type)
            self.send_header("Content-Length", str(size))
            self._headers_common(True)
            for k, v in r.headers.items():
                self.send_header(k, v)
            self.end_headers()
            if head:
                return
            while True:
                chunk = f.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    # ------------------------------------------------------------------ SSE
    def _sse(self, query: dict) -> None:
        srv = self.server
        with srv._sse_lock:
            if srv.sse_clients >= MAX_SSE_CLIENTS:
                return self._error(503, "too_many_streams", "Too many open event streams")
            srv.sse_clients += 1
        sub = events.BUS.subscribe(maxsize=2000)
        self.close_connection = True
        try:
            last_hdr = self.headers.get("Last-Event-ID") or query.get("last_id") or ""
            try:
                last_id = int(last_hdr) if last_hdr else None
            except ValueError:
                last_id = None
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self._headers_common(False)
            self.end_headers()
            self.wfile.write(b"retry: 3000\n: connected\n\n")
            self.wfile.flush()
            sent = 0
            if last_id is not None:
                for ev in events.BUS.since(last_id):
                    self._sse_write(ev)
                    sent = ev["id"]
            last_beat = time.monotonic()
            while not srv.shutting_down.is_set():
                ev = sub.get(timeout=1.0)
                if ev is not None:
                    if ev["id"] <= sent:
                        continue
                    self._sse_write(ev)
                    sent = ev["id"]
                    last_beat = time.monotonic()
                elif time.monotonic() - last_beat >= SSE_HEARTBEAT_S:
                    self.wfile.write(b": hb\n\n")
                    self.wfile.flush()
                    last_beat = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout, OSError):
            pass
        finally:
            sub.close()
            with srv._sse_lock:
                srv.sse_clients -= 1

    def _sse_write(self, ev: dict) -> None:
        data = json_dumps(ev).replace("\r", "").replace("\n", "\\n")
        etype = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(ev.get("type", "message")))
        self.wfile.write(f"id: {ev['id']}\nevent: {etype}\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    # ------------------------------------------------------------------ static
    def _resolve_static(self, path: str) -> Optional[Path]:
        segs = [s for s in path.split("/") if s]
        if not segs:
            return None
        if any(not _SEGMENT_RX.fullmatch(s) or s.startswith(".") or ".." in s for s in segs):
            return None
        if "\\" in path or ":" in path:
            return None
        if segs[0] == "assets":
            root, rel = self.server.assets_root, segs[1:]
        else:
            root, rel = self.server.web_root, segs
        if not rel:
            return None
        ext = os.path.splitext(rel[-1])[1].lower()
        if ext not in MIME or _DENY_NAME_RX.search(rel[-1]):
            return None
        try:
            root_r = root.resolve()
            cand = root_r.joinpath(*rel).resolve()
        except (OSError, RuntimeError):
            return None
        if root_r not in cand.parents or not cand.is_file():
            return None
        return cand

    def _handle_static(self, path: str) -> None:
        if path in ("/", "/index.html"):
            return self._serve_index()
        f = self._resolve_static(path)
        if f is None:
            last = path.rstrip("/").rsplit("/", 1)[-1]
            if "." not in last and not path.startswith("/assets/"):
                return self._serve_index()          # SPA fallback (client-side routes)
            return self._error(404, "not_found", "Not found", api=False)
        self._serve_file(f)

    def _serve_index(self) -> None:
        idx = self.server.web_root / "index.html"
        try:
            html = idx.read_text(encoding="utf-8")
        except OSError:
            html = ("<!doctype html><meta charset=utf-8><title>ARK Server Studio</title>"
                    "<meta name=\"asm-token\" content=\"__ASM_TOKEN__\">"
                    "<p>UI files are missing (web/index.html). The API is running.</p>")
        body = html.replace(TOKEN_PLACEHOLDER, self.server.token).encode("utf-8")
        self._send(200, body, MIME[".html"], api=False, extra={"Cache-Control": "no-store"},
                   head=self.command == "HEAD")

    def _serve_file(self, f: Path) -> None:
        try:
            st = f.stat()
        except OSError:
            return self._error(404, "not_found", "Not found", api=False)
        etag = file_etag(st)
        lm = formatdate(st.st_mtime, usegmt=True)
        inm = self.headers.get("If-None-Match")
        ims = self.headers.get("If-Modified-Since")
        not_modified = False
        if inm is not None:
            not_modified = etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*"
        elif ims:
            try:
                not_modified = int(st.st_mtime) <= int(parsedate_to_datetime(ims).timestamp())
            except (TypeError, ValueError, IndexError, OverflowError):
                not_modified = False
        common = {"ETag": etag, "Last-Modified": lm, "Cache-Control": "no-cache"}
        if not_modified:
            self.send_response(304)
            for k, v in common.items():
                self.send_header(k, v)
            self._headers_common(False)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        ext = f.suffix.lower()
        ctype = MIME.get(ext, "application/octet-stream")
        try:
            raw = f.read_bytes()
        except OSError:
            return self._error(404, "not_found", "Not found", api=False)
        extra = dict(common)
        if ext in COMPRESSIBLE:
            extra["Vary"] = "Accept-Encoding"
            if len(raw) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                raw = self.server.gzip_cache.get((str(f), st.st_mtime_ns, st.st_size), raw)
                extra["Content-Encoding"] = "gzip"
        self._send(200, raw, ctype, api=False, extra=extra, head=self.command == "HEAD")
