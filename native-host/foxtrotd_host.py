#!/usr/bin/env python3
"""foxtrotd native messaging host.

Spawned by the browser when the agent add-on calls runtime.connectNative.
Bridges the browser's stdio (4-byte native-endian length + UTF-8 JSON) to a
Unix stream socket (one JSON object per line) at $FOXTROTD_SOCKET.

Replies go to the socket client that sent the matching id; events (no id) go
to every client. The last `hello` is replayed to clients that connect later.
"""
import base64
import json
import os
import signal
import socket
import struct
import sys
import threading
import uuid

NATIVE_LIMIT = 1024 * 1024  # the browser rejects larger host->browser messages
CHUNK_RAW = 512 * 1024  # raw bytes per chunk (~700 KB once base64 encoded)
MAX_MESSAGE = 64 * 1024 * 1024


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()

    def send(self, line):
        with self.lock:
            self.sock.sendall(line)


class Host:
    def __init__(self, path):
        self.path = path
        self.stdin = sys.stdin.buffer
        self.stdout = sys.stdout.buffer
        self.out_lock = threading.Lock()
        self.lock = threading.Lock()
        self.clients = {}  # client id -> Client
        self.owners = {}  # message id -> client id
        self.hello = None
        self.server = None

    # ---- lifecycle ----------------------------------------------------------

    def shutdown(self, code=0):
        try:
            os.unlink(self.path)
        except OSError:
            pass
        os._exit(code)

    def serve(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(self.path)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        self.server.listen(16)
        threading.Thread(target=self.accept_loop, daemon=True).start()
        self.stdin_loop()

    # ---- socket side --------------------------------------------------------

    def accept_loop(self):
        n = 0
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            n += 1
            client = Client(conn)
            with self.lock:
                self.clients[n] = client
                hello = self.hello
            if hello is not None:
                try:
                    client.send(hello)
                except OSError:
                    pass
            threading.Thread(target=self.client_loop, args=(n, client), daemon=True).start()

    def client_loop(self, cid, client):
        try:
            with client.sock.makefile("rb") as reader:
                for line in reader:
                    line = line.strip()
                    if line:
                        self.from_client(cid, client, line)
        except OSError:
            pass
        finally:
            with self.lock:
                self.clients.pop(cid, None)
                for mid in [m for m, c in self.owners.items() if c == cid]:
                    del self.owners[mid]
            try:
                client.sock.close()
            except OSError:
                pass

    def reply(self, client, obj):
        try:
            client.send(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        except OSError:
            pass

    def from_client(self, cid, client, line):
        try:
            msg = json.loads(line)
        except ValueError:
            self.reply(client, {"v": 2, "type": "error", "error": "bad_request", "detail": "not JSON"})
            return
        if not isinstance(msg, dict):
            self.reply(client, {"v": 2, "type": "error", "error": "bad_request", "detail": "not an object"})
            return
        mid = msg.get("id")
        if msg.get("type") == "host.ping":
            self.reply(client, {"v": 2, "type": "host.ping.result", "id": mid, "pid": os.getpid()})
            return
        if len(line) > MAX_MESSAGE:
            self.reply(client, {"v": 2, "type": "error", "id": mid, "error": "too_large",
                                "detail": "messages are capped at 64 MB; use blobs"})
            return
        if isinstance(mid, str):
            with self.lock:
                self.owners[mid] = cid
        self.to_browser(line, mid)

    # ---- browser side -------------------------------------------------------

    def write_frame(self, data):
        self.stdout.write(struct.pack("=I", len(data)))
        self.stdout.write(data)

    def to_browser(self, data, mid):
        try:
            with self.out_lock:
                if len(data) <= NATIVE_LIMIT:
                    self.write_frame(data)
                else:
                    chunk_id = uuid.uuid4().hex
                    count = (len(data) + CHUNK_RAW - 1) // CHUNK_RAW
                    for index in range(count):
                        part = data[index * CHUNK_RAW:(index + 1) * CHUNK_RAW]
                        chunk = {"type": "chunk", "id": mid, "chunkId": chunk_id, "index": index,
                                 "count": count, "data": base64.b64encode(part).decode("ascii")}
                        self.write_frame(json.dumps(chunk, separators=(",", ":")).encode())
                self.stdout.flush()
        except (BrokenPipeError, OSError):
            self.shutdown()

    def read_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            part = self.stdin.read(n - len(buf))
            if not part:
                return None
            buf += part
        return bytes(buf)

    def stdin_loop(self):
        while True:
            header = self.read_exact(4)
            if header is None:
                break  # stdin closed: the browser is gone
            (length,) = struct.unpack("=I", header)
            data = self.read_exact(length)
            if data is None:
                break
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.from_browser(msg, data + b"\n")
        self.shutdown()

    def from_browser(self, msg, line):
        mid = msg.get("id")
        with self.lock:
            if mid is None:
                if msg.get("type") == "hello":
                    self.hello = line
                targets = list(self.clients.values())
            else:
                owner = self.owners.pop(mid, None) if isinstance(mid, str) else None
                target = self.clients.get(owner)
                targets = [target] if target else []
        for client in targets:
            try:
                client.send(line)
            except OSError:
                pass


def main():
    path = os.environ.get("FOXTROTD_SOCKET")
    if not path:
        sys.stderr.write("foxtrotd_host: FOXTROTD_SOCKET is not set\n")
        return 1
    host = Host(path)
    signal.signal(signal.SIGTERM, lambda *_: host.shutdown())
    signal.signal(signal.SIGINT, lambda *_: host.shutdown())
    host.serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
