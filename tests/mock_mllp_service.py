"""An in-process fake HL7 v2 endpoint speaking MLLP over a local socket.

It reads one framed message per connection, hands the text to a responder, and
writes back whatever bytes the responder returns (framed or not, so tests can
send malformed replies). Returning None closes the connection without a reply.
Bytes that don't start an MLLP frame, such as a TLS greeting, are never a message.
With an ``ssl_context`` it speaks TLS, with ``hold_open`` it keeps the
connection open after the reply until that event is set, and with ``drip`` it
sends the reply one byte at a time, that many seconds apart.
"""

from __future__ import annotations

import socketserver
import ssl
import threading
import time
from collections.abc import Callable

START = b"\x0b"
END = b"\x1c\x0d"

Responder = Callable[[str], "bytes | None"]


def frame(message: str) -> bytes:
    return START + message.encode("utf-8") + END


def field(message: str, segment: str, number: int) -> str:
    """HL7 field ``number`` of the first ``segment`` (MSH-1 is the separator)."""
    for line in message.split("\r"):
        if line.startswith(segment + "|"):
            parts = line.split("|")
            index = number - 1 if segment == "MSH" else number
            return parts[index] if index < len(parts) else ""
    return ""


def rsp_k22(request: str, patients: list[tuple[str, str]], *, ack: str = "AA") -> bytes:
    """A QBP^Q22 answer: MSA, QAK and one PID per (id, name) pair."""
    ctrl = field(request, "MSH", 10)
    status = "OK" if patients else "NF"
    lines = [
        "MSH|^~\\&|FAKE_EMR|FAKE_HOSP|LEGACY2MCP|LEGACY2MCP|20260101000000||RSP^K22^RSP_K21|R1|P|2.5",
        f"MSA|{ack}|{ctrl}",
        f"QAK|{field(request, 'QPD', 2)}|{status}",
        "QPD|" + request.split("QPD|", 1)[1].split("\r", 1)[0],
    ]
    for i, (pid, name) in enumerate(patients, 1):
        lines.append(f"PID|{i}||{pid}^^^FAKE^MR||{name}")
    return frame("\r".join(lines) + "\r")


class FakeMllpEndpoint:
    def __init__(
        self,
        responder: Responder,
        *,
        ssl_context: ssl.SSLContext | None = None,
        hold_open: threading.Event | None = None,
        drip: float | None = None,
    ):
        self.requests: list[str] = []
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def setup(self) -> None:
                if ssl_context is not None:
                    self.request = ssl_context.wrap_socket(self.request, server_side=True)

            def finish(self) -> None:
                # socketserver only closes the plain socket it accepted.
                self.request.close()

            def handle(self) -> None:
                data = b""
                while not (data.startswith(START) and END in data):
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                text = data[1 : data.index(END)].decode("utf-8")
                outer.requests.append(text)
                reply = responder(text)
                if reply is None:
                    return
                if drip is None:
                    self.request.sendall(reply)
                else:
                    for byte in reply:
                        self.request.sendall(bytes([byte]))
                        time.sleep(drip)
                if hold_open is not None:
                    hold_open.wait(5)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(self, request: object, client_address: object) -> None:
                """Stay quiet: a test that refuses a TLS handshake ends up here."""

        self._server = Server(("127.0.0.1", 0), Handler)
        self.host, self.port = self._server.server_address
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    def __enter__(self) -> FakeMllpEndpoint:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
