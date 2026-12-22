"""
A tiny in-process MQTT 3.1.1 broker for the MQTT adapter tests. It speaks
just enough of the protocol over real TCP -- CONNECT with username and
password, SUBSCRIBE with `+`/`#` filters, retained messages, PUBLISH at
QoS 0 and 1, PINGREQ, DISCONNECT -- that the adapter's real paho-mqtt
client runs against it offline, the way the REST and GraphQL tests run
against in-process Flask apps.
"""

from __future__ import annotations

import socket
import socketserver
import struct
import threading
import time


def topic_matches(topic_filter: str, topic: str) -> bool:
    filter_levels = topic_filter.split("/")
    topic_levels = topic.split("/")
    for i, level in enumerate(filter_levels):
        if level == "#":
            return True
        if i >= len(topic_levels):
            return False
        if level != "+" and level != topic_levels[i]:
            return False
    return len(filter_levels) == len(topic_levels)


def _read_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("client closed")
        data += chunk
    return data


def _encode_length(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _string(data: bytes, pos: int) -> tuple[str, int]:
    (length,) = struct.unpack_from("!H", data, pos)
    pos += 2
    return data[pos : pos + length].decode("utf-8"), pos + length


def _publish_packet(topic: str, payload: bytes, retain: bool) -> bytes:
    # Delivered at QoS 0, so there is no packet id to track.
    encoded = topic.encode("utf-8")
    body = struct.pack("!H", len(encoded)) + encoded + payload
    return bytes([0x30 | (1 if retain else 0)]) + _encode_length(len(body)) + body


class MqttTestBroker:
    """Start with `start()`; `port` is an ephemeral localhost port."""

    def __init__(self, username: str | None = None, password: str | None = None):
        self.username = username
        self.password = password
        self.retained: dict[str, bytes] = {}
        # Every PUBLISH a client sent: (topic, payload, qos, retain).
        self.published: list[tuple[str, bytes, int, bool]] = []
        # Every filter a client subscribed to.
        self.subscriptions: list[str] = []
        # When set, a SUBSCRIBE is refused (SUBACK 0x80).
        self.refuse_subscriptions = False
        # When set, the broker never sends PUBACK.
        self.drop_pubacks = False
        self._subscribers: list[tuple[socket.socket, threading.Lock, str]] = []
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    def start(self) -> MqttTestBroker:
        broker = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                broker._serve(self.request)

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def publish_later(self, topic: str, payload: bytes, delay: float, retain: bool = False) -> None:
        """Publish as another client would, `delay` seconds from now."""

        def run() -> None:
            time.sleep(delay)
            self._route(topic, payload, retain)

        threading.Thread(target=run, daemon=True).start()

    def _route(self, topic: str, payload: bytes, retain: bool) -> None:
        with self._lock:
            if retain:
                if payload:
                    self.retained[topic] = payload
                else:
                    self.retained.pop(topic, None)
            targets = [(s, lock) for s, lock, f in self._subscribers if topic_matches(f, topic)]
        packet = _publish_packet(topic, payload, retain=False)
        for sock, lock in targets:
            try:
                with lock:
                    sock.sendall(packet)
            except OSError:
                pass

    def _serve(self, sock: socket.socket) -> None:
        send_lock = threading.Lock()

        def send(data: bytes) -> None:
            with send_lock:
                sock.sendall(data)

        try:
            while True:
                header = _read_exact(sock, 1)[0]
                length, multiplier = 0, 1
                while True:
                    byte = _read_exact(sock, 1)[0]
                    length += (byte & 0x7F) * multiplier
                    multiplier *= 128
                    if not byte & 0x80:
                        break
                body = _read_exact(sock, length) if length else b""
                kind = header >> 4

                if kind == 1:  # CONNECT
                    code = self._connect_code(body)
                    send(b"\x20\x02\x00" + bytes([code]))
                    if code:
                        return
                elif kind == 8:  # SUBSCRIBE
                    (packet_id,) = struct.unpack_from("!H", body, 0)
                    pos, granted, filters = 2, [], []
                    while pos < len(body):
                        topic_filter, pos = _string(body, pos)
                        qos = body[pos]
                        pos += 1
                        filters.append(topic_filter)
                        granted.append(0x80 if self.refuse_subscriptions else min(qos, 1))
                    suback = struct.pack("!H", packet_id) + bytes(granted)
                    send(b"\x90" + _encode_length(len(suback)) + suback)
                    if self.refuse_subscriptions:
                        continue
                    with self._lock:
                        self.subscriptions.extend(filters)
                        for topic_filter in filters:
                            self._subscribers.append((sock, send_lock, topic_filter))
                        retained = [
                            (t, p) for t, p in self.retained.items() if any(topic_matches(f, t) for f in filters)
                        ]
                    for topic, payload in retained:
                        send(_publish_packet(topic, payload, retain=True))
                elif kind == 3:  # PUBLISH
                    qos = (header >> 1) & 0x03
                    retain = bool(header & 0x01)
                    topic, pos = _string(body, 0)
                    packet_id = None
                    if qos:
                        (packet_id,) = struct.unpack_from("!H", body, pos)
                        pos += 2
                    payload = body[pos:]
                    with self._lock:
                        self.published.append((topic, payload, qos, retain))
                    self._route(topic, payload, retain)
                    if qos and not self.drop_pubacks:
                        send(b"\x40\x02" + struct.pack("!H", packet_id))
                elif kind == 12:  # PINGREQ
                    send(b"\xd0\x00")
                elif kind == 14:  # DISCONNECT
                    return
        except (ConnectionError, OSError):
            return
        finally:
            with self._lock:
                self._subscribers = [entry for entry in self._subscribers if entry[0] is not sock]
            sock.close()

    def _connect_code(self, body: bytes) -> int:
        """CONNACK return code: 0 accepted, 4 bad username or password."""
        if self.username is None:
            return 0
        _, pos = _string(body, 0)  # protocol name
        flags = body[pos + 1]
        pos += 4  # level, flags, keepalive
        _, pos = _string(body, pos)  # client id
        if flags & 0x04:  # will
            _, pos = _string(body, pos)
            _, pos = _string(body, pos)
        username = password = None
        if flags & 0x80:
            username, pos = _string(body, pos)
        if flags & 0x40:
            password, pos = _string(body, pos)
        return 0 if (username, password) == (self.username, self.password) else 4
