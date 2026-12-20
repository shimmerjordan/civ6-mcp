"""Loopback web server between the control panel page and the :class:`Controller`.

- ``GET /`` and ``GET /static/<path>``: the page (no secrets in it)
- ``GET /api/state``: everything the page shows (needs the ``X-Mentor-Token`` header)
- ``POST /api/action/<name>``: run an action, JSON body (needs the header)
- ``GET /api/events?token=...``: server-sent events (EventSource cannot send headers)
- ``GET /api/term?token=...``: the agy terminal's output as server-sent events; what
  is typed goes back through the ``term_input`` action

It listens on 127.0.0.1 only, on a random port, and checks the Host header so a
web page in a browser cannot reach it through DNS rebinding. The token is new
every start and only the panel window knows it.
"""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import queue
import secrets
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)

MAX_BODY = 1 << 20
PING_EVERY_S = 15.0
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


def _json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


class _PanelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Log instead of printing to stderr (which is gui-console.log in the .exe)."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            # A reloaded or closed page drops its connections: not an error.
            log.debug("panel connection from %s dropped: %r", client_address, exc)
            return
        log.exception("panel request from %s failed", client_address)


class PanelServer:
    def __init__(
        self,
        controller: Any,
        static_dir: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
    ):
        self.controller = controller
        self.static_dir = Path(static_dir).resolve()
        self.token = token or secrets.token_urlsafe(24)
        self.host = host
        self._httpd = _PanelHTTPServer((host, port), self._handler_class())
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    @property
    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def page_url(self, *, shots: bool = False) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}" + (
            "&shots=1" if shots else ""
        )

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="panel-http", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._httpd.shutdown()
        self._httpd.server_close()

    def token_ok(self, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(str(value), self.token)

    # ------------------------------------------------------------------

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "CivMentorPanel"

            def log_message(
                self, fmt: str, *args: Any
            ) -> None:  # keep the console quiet
                log.debug("http: " + fmt, *args)

            # -- helpers ----------------------------------------------------

            def _send(
                self,
                status: int,
                body: bytes,
                content_type: str,
                *,
                extra: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _send_json(self, status: int, obj: Any, *, close: bool = False) -> None:
                # close: the request body was not read, so this connection
                # cannot carry another request (the body would be parsed as one).
                self._send(
                    status,
                    _json(obj),
                    "application/json; charset=utf-8",
                    extra={"Connection": "close"} if close else None,
                )

            def _host_ok(self) -> bool:
                return (self.headers.get("Host") or "") in server.allowed_hosts

            def _origin_ok(self) -> bool:
                origin = self.headers.get("Origin")
                return origin is None or origin in {
                    f"http://{h}" for h in server.allowed_hosts
                }

            # -- GET --------------------------------------------------------

            def do_GET(self) -> None:  # noqa: N802
                if not self._host_ok():
                    self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
                    return
                parts = urlsplit(self.path)
                path = parts.path
                if path in ("/", "/index.html"):
                    self._static("index.html")
                elif path.startswith("/static/"):
                    self._static(path[len("/static/") :])
                elif path == "/api/state":
                    if not server.token_ok(self.headers.get("X-Mentor-Token")):
                        self._send_json(
                            HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "bad token"}
                        )
                        return
                    try:
                        state = server.controller.state()
                    except Exception as exc:
                        log.exception("state failed")
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"ok": False, "error": str(exc)},
                        )
                        return
                    # A page that closes meanwhile drops the connection: handle_error stays quiet.
                    self._send_json(HTTPStatus.OK, state)
                elif path in ("/api/events", "/api/term"):
                    token = parse_qs(parts.query).get("token", [""])[0]
                    if not server.token_ok(token):
                        self._send(HTTPStatus.UNAUTHORIZED, b"bad token", "text/plain")
                        return
                    if path == "/api/events":
                        self._events()
                    elif getattr(server.controller, "terminal", None) is not None:
                        self._term()
                    else:
                        self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                else:
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

            def do_HEAD(self) -> None:  # noqa: N802
                self.do_GET()

            def _static(self, name: str) -> None:
                target = (server.static_dir / name).resolve()
                if (
                    server.static_dir
                    not in target.parents  # also refuses ../ and links out
                    or not target.is_file()
                ):
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                    return
                ctype = (
                    CONTENT_TYPES.get(target.suffix.lower())
                    or mimetypes.guess_type(target.name)[0]
                    or "application/octet-stream"
                )
                extra = (
                    {"Content-Security-Policy": CSP}
                    if target.suffix == ".html"
                    else None
                )
                self._send(HTTPStatus.OK, target.read_bytes(), ctype, extra=extra)

            def _events(self) -> None:
                hub = server.controller.hub
                q = hub.subscribe()
                try:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(b"retry: 1500\n\n")
                    self.wfile.flush()
                    while not server._stopping.is_set():
                        try:
                            msg = q.get(timeout=PING_EVERY_S)
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            continue
                        self.wfile.write(b"data: " + _json(msg) + b"\n\n")
                        self.wfile.flush()
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                    OSError,
                ):
                    pass
                finally:
                    hub.unsubscribe(q)
                    self.close_connection = True

            def _term(self) -> None:
                terminal = server.controller.terminal
                sub, replay = terminal.subscribe()
                try:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(b"retry: 1000\n\ndata: " + _json(replay) + b"\n\n")
                    self.wfile.flush()
                    while not server._stopping.is_set():
                        if (
                            sub.overflow
                        ):  # the page fell behind: start it over from the buffer
                            msg = terminal.resync(sub)
                        else:
                            try:
                                msg = sub.queue.get(timeout=PING_EVERY_S)
                            except queue.Empty:
                                self.wfile.write(b": ping\n\n")
                                self.wfile.flush()
                                continue
                        self.wfile.write(b"data: " + _json(msg) + b"\n\n")
                        self.wfile.flush()
                except OSError:  # the page closed or reloaded
                    pass
                finally:
                    terminal.unsubscribe(sub)
                    self.close_connection = True

            # -- POST -------------------------------------------------------

            def do_POST(self) -> None:  # noqa: N802
                # Read the body before any answer, refusals included: an
                # unread body would be taken for the next request, and closing
                # a socket with unread data resets it (the client can lose the
                # answer). Only a body we will not read closes the connection.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    too_large = length > MAX_BODY
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                        if too_large
                        else HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "too large" if too_large else "bad length",
                        },
                        close=True,
                    )
                    return
                raw = self.rfile.read(length) if length else b"{}"
                if not self._host_ok() or not self._origin_ok():
                    self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
                    return
                if not server.token_ok(self.headers.get("X-Mentor-Token")):
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "bad token"}
                    )
                    return
                path = urlsplit(self.path).path
                if not path.startswith("/api/action/"):
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"}
                    )
                    return
                name = path[len("/api/action/") :]
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if not isinstance(body, dict):
                        raise ValueError("body must be an object")
                except (ValueError, UnicodeDecodeError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": f"bad json: {exc}"},
                    )
                    return
                try:
                    result = server.controller.action(name, body)
                except KeyError as exc:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)}
                    )
                    return
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.OK, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # report, never crash the server thread
                    log.exception("action %s failed", name)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "result": result})

        return Handler
