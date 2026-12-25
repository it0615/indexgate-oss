"""IndexGate's local management command and development listener."""

import argparse
import json
import sys
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

from .http import create_app
from .retrieval import ANALYZERS, DEFAULT_ANALYZER
from .store import IndexGateError, Store


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise IndexGateError("invalid_input", message)


class _RequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        # The default access log would include the caller's search terms.
        return


def _parser():
    parser = _ArgumentParser(prog="indexgate", description="Offline search index releases")
    parser.add_argument("--state", type=Path, required=True, help="local state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="fix the evaluation suite").add_argument(
        "--suite", type=Path, required=True
    )
    build = commands.add_parser("build", help="build an immutable index")
    build.add_argument("--corpus", type=Path, required=True)
    build.add_argument("--analyzer", choices=ANALYZERS, default=DEFAULT_ANALYZER)
    commands.add_parser("evaluate", help="score a candidate against the active index").add_argument(
        "--candidate", required=True
    )
    compare = commands.add_parser("compare", help="show per-query wins and losses of a report")
    compare.add_argument("--report", required=True)
    compare.add_argument("--seed", type=int, default=0)
    compare.add_argument("--resamples", type=int, default=10_000)
    promote = commands.add_parser("promote", help="activate a passing candidate")
    promote.add_argument("--report", required=True)
    promote.add_argument("--expect-generation", type=int, required=True)
    commands.add_parser("rollback", help="restore the previous index").add_argument(
        "--expect-generation", type=int, required=True
    )
    commands.add_parser("status", help="show the active index and generation")
    commands.add_parser("history", help="show committed changes in order")
    search = commands.add_parser("search", help="query the active index")
    search.add_argument("--query", required=True)
    search.add_argument("--k", type=int, default=5)
    serve = commands.add_parser("serve", help="start the local read-only HTTP listener")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    return parser


def _write_json(payload, stream):
    print(json.dumps(payload, allow_nan=False), file=stream, flush=True)


def _serve(store, host, port):
    if not 0 <= port <= 65535:
        raise IndexGateError("invalid_input", "port must be between 0 and 65535")
    try:
        server = make_server(host, port, create_app(store), handler_class=_RequestHandler)
    except OSError as error:
        raise IndexGateError("storage_error", f"cannot start HTTP listener: {error}") from error
    with server:
        _write_json(
            {"status": "listening", "host": server.server_address[0], "port": server.server_port},
            sys.stdout,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv=None):
    """Execute one command and return its process exit code."""
    try:
        parameters = vars(_parser().parse_args(argv))
    except IndexGateError as error:
        _write_json({"error": {"code": error.code, "message": str(error)}}, sys.stderr)
        return 2

    command = parameters.pop("command")
    store = Store(parameters.pop("state"))
    try:
        if command == "serve":
            _serve(store, **parameters)
        else:
            _write_json(getattr(store, command)(**parameters), sys.stdout)
    except IndexGateError as error:
        _write_json({"error": {"code": error.code, "message": str(error)}}, sys.stderr)
        return 1
    return 0
