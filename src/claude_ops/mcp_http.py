"""The HTTP side of an MCP server that every session on a machine shares.

One place for the transport and for who may use it, so each shared server does not write its own:

    mcp_http.serve(answer, "127.0.0.1", 8767, token="...")

`answer` takes one JSON-RPC message and returns the answer, or None for a message that needs none. Several servers
share one address when `answer` is a dict of them by path, each with a token of its own or none:

    mcp_http.serve({"/notes/mcp": mcp_http.Route(notes, "..."), "/mail/mcp": mcp_http.Route(mail, "...")})

It speaks the Streamable HTTP transport in its simplest conformant shape. A POST with a request answers
200 with one JSON object, and a POST with a notification or a response answers 202 with no body. It offers
no event stream, so a GET answers 405, and it keeps no session, so it assigns no session id. The transport
allows both, and that is what lets one server answer every session without telling them apart.

It listens on the loopback address unless told otherwise. A request whose Origin is another site is refused,
since a page open in any browser on the machine could otherwise call it. With a token, a request without
that token is refused too, which also keeps out other users of the machine and containers that reach the
host's loopback address.
"""
from __future__ import annotations

import hmac
import http.server
import ipaddress
import json
import socketserver
import threading
from typing import Callable, NamedTuple, Optional

HOST = "127.0.0.1"
#: an Origin header is refused unless it is one of these. A browser sends Origin and a command-line
#: client does not, so a missing one is allowed and a foreign one is not.
OK_ORIGINS = ("http://localhost", "http://127.0.0.1", "https://localhost", "https://127.0.0.1")
#: the largest request body read, in bytes
BODY_MAX = 32 * 1024 * 1024

Answer = Callable[[dict], Optional[dict]]


class Route(NamedTuple):
    """One server behind an address that holds several."""
    answer: Answer
    token: Optional[str] = None


def origin_ok(origin: str | None) -> bool:
    """True when a request's Origin may use this server. No Origin at all is a command-line client."""
    if not origin:
        return True
    return any(origin == o or origin.startswith(o + ":") for o in OK_ORIGINS)


def token_ok(header: str | None, token: str | None) -> bool:
    """True when no token is asked for, or the Authorization header carries it."""
    if not token:
        return True
    return hmac.compare_digest((header or "").encode(), f"Bearer {token}".encode())


def loopback(host: str) -> bool:
    """True when only this machine can reach `host`. A name other than localhost is not looked up, so it is not."""
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def handler(answer: Answer | dict[str, Route], token: str | None = None) -> type:
    """An http.server handler class that passes each message to `answer`, or to the one of its path."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):      # noqa: A002 - the base class names it
            pass                                 # ⛔ never log a request: its text is the user's

        def _send(self, code: int, body: bytes = b"") -> None:
            self.send_response(code)
            if body:
                self.send_header("Content-Type", "application/json")
            if code >= 400:
                # the request's body may be unread, and the next request must not start inside it
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):                        # noqa: N802 - the base class names it
            self._send(405)

        def do_DELETE(self):                     # noqa: N802
            self._send(405)

        def do_POST(self):                       # noqa: N802
            if not origin_ok(self.headers.get("Origin")):
                self._send(403)
                return
            to = answer.get(self.path.partition("?")[0]) if isinstance(answer, dict) else Route(answer, token)
            if to is None:
                self._send(404)
                return
            if not token_ok(self.headers.get("Authorization"), to.token):
                self._send(401)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= BODY_MAX:
                    self._send(413)
                    return
                msg = json.loads(self.rfile.read(length) or b"null")
            except ValueError:
                self._send(400)
                return
            if not isinstance(msg, dict):
                self._send(400)
                return
            out = to.answer(msg)
            if out is None:
                self._send(202)                  # a notification or a response: accepted, no body
                return
            self._send(200, json.dumps(out).encode())

    return Handler


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    #: every session on a machine may connect in the same moment, after a restart
    request_queue_size = 128


def serve(answer: Answer | dict[str, Route], host: str = HOST, port: int = 0, *, token: str | None = None,
          ready: Callable[[int], None] | None = None, stop: threading.Event | None = None) -> int:
    """Answer requests until interrupted, or until `stop` is set. `ready` is called with the port that was
    bound, which matters when port is 0 and the operating system chooses one."""
    with _Server((host, port), handler(answer, token)) as httpd:
        if stop is not None:
            threading.Thread(target=lambda: (stop.wait(), httpd.shutdown()), daemon=True).start()
        if ready is not None:
            ready(httpd.server_address[1])
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def listen_at(where: str, default_port: int = 0) -> tuple[str, int]:
    """`host:port`, `:port` or `port` as (host, port)."""
    head, _, tail = where.rpartition(":")
    return head or HOST, int(tail or default_port)
