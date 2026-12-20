"""Tiny route registry used by web/server.py. API modules register handlers with @route.

    @route("GET", "/api/servers/{sid}/backups")
    def list_backups(req: Request): return [...]

Handlers return a JSON-serialisable value (dict/list/None) or a Response for files/streams.
Raise ApiError for expected errors.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

API_MODULES = ["api_app", "api_settings", "api_servers", "api_engine_b", "api_ops", "fleet", "backup_trial"]


class ApiError(Exception):
    def __init__(self, status: int, code: str, key: Optional[str] = None, message: str = "", **params):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.key = key or f"error.{code}"
        self.message = message or code
        self.params = params

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "key": self.key, "message": self.message, "params": self.params}}


@dataclass
class Request:
    method: str
    path: str
    params: dict = field(default_factory=dict)     # path params
    query: dict = field(default_factory=dict)      # first value per query key
    json: Any = None                               # parsed JSON body ({} if none)
    raw: bytes = b""
    headers: Any = None                            # http.client.HTTPMessage
    handler: Any = None                            # BaseHTTPRequestHandler (for streaming responses)


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = "application/octet-stream"
    headers: dict = field(default_factory=dict)
    file_path: Optional[str] = None                # stream a file instead of body


_ROUTES: list[tuple[str, re.Pattern, Callable, str]] = []


def _compile(pattern: str) -> re.Pattern:
    rx = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern.rstrip("/"))
    return re.compile("^" + rx + "/?$")


def route(method: str, pattern: str):
    def deco(fn: Callable):
        _ROUTES.append((method.upper(), _compile(pattern), fn, pattern))
        return fn
    return deco


def match(method: str, path: str) -> tuple[Optional[Callable], dict, bool]:
    """-> (handler, params, path_exists). path_exists True with handler None means 405."""
    path_exists = False
    for m, rx, fn, _ in _ROUTES:
        mo = rx.match(path)
        if mo:
            path_exists = True
            if m == method.upper():
                return fn, mo.groupdict(), True
    return None, {}, path_exists


def routes() -> list[tuple[str, str]]:
    return [(m, p) for m, _, _, p in _ROUTES]


def body(req: Request, *required: str) -> dict:
    """Return req.json as dict, raising 400 if not a dict or a required key is missing."""
    data = req.json if isinstance(req.json, dict) else None
    if data is None:
        raise ApiError(400, "bad_json", "error.bad_json", "JSON object body expected")
    for k in required:
        if k not in data:
            raise ApiError(400, "missing_field", "error.missing_field", f"missing field {k}", field=k)
    return data
