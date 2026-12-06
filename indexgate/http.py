"""The read-only WSGI surface for IndexGate."""

import json
import re
from http import HTTPStatus
from urllib.parse import parse_qs

from .store import IndexGateError


_PATHS = {"/healthz", "/readyz", "/v1/search"}
_PUBLIC_ERRORS = {
    "invalid_input": "provide one nonempty q and one optional positive integer k",
    "not_initialized": "the channel is not initialized",
    "not_ready": "no active index is available",
    "integrity_error": "the active index failed its integrity check",
    "storage_error": "index storage is unavailable",
}


def _json(start_response, status, payload, extra_headers=()):
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
    start_response(f"{status.value} {status.phrase}", headers + list(extra_headers))
    return [body]


def _error(code, message):
    return {"error": {"code": code, "message": message}}


def _search_parameters(query_string):
    try:
        if re.search(r"%(?![0-9a-fA-F]{2})", query_string):
            raise ValueError("malformed percent escape")
        params = parse_qs(
            query_string, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=2
        )
        (query,) = params.pop("q")
        (raw_k,) = params.pop("k", ["5"])
        k = int(raw_k)
        if params or not query.strip() or not raw_k.isascii() or not raw_k.isdecimal() or k < 1:
            raise ValueError("invalid search parameters")
    except (KeyError, ValueError) as error:
        raise IndexGateError("invalid_input", _PUBLIC_ERRORS["invalid_input"]) from error
    return query, k


def create_app(store):
    """Return a WSGI app using the same search snapshots as the CLI."""
    def app(environ, start_response):
        path = environ["PATH_INFO"]
        if path not in _PATHS:
            return _json(start_response, HTTPStatus.NOT_FOUND, _error("not_found", "route not found"))
        if environ["REQUEST_METHOD"] != "GET":
            return _json(
                start_response,
                HTTPStatus.METHOD_NOT_ALLOWED,
                _error("method_not_allowed", "only GET is allowed"),
                [("Allow", "GET")],
            )
        if path == "/healthz":
            return _json(start_response, HTTPStatus.OK, {"status": "ok"})
        try:
            if path == "/readyz":
                data = {"status": "ready", **store.ready()}
            else:
                query, k = _search_parameters(environ["QUERY_STRING"])
                data = store.search(query, k=k)
        except IndexGateError as error:
            code = error.code
            if code == "invalid_input":
                status = HTTPStatus.BAD_REQUEST
            else:
                status = HTTPStatus.SERVICE_UNAVAILABLE
            return _json(
                start_response, status, _error(code, _PUBLIC_ERRORS.get(code, "index is unavailable"))
            )
        return _json(start_response, HTTPStatus.OK, data)

    return app
