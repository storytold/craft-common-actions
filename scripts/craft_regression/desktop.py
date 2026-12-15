"""Small authenticated JSON-lines client for Craft desktop test adapters."""

import hashlib
import hmac
import json
import secrets
import socket
import time

from .manifest import Invalid, require


class Control:
    def __init__(self, stream):
        self.stream = stream
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params}
        self.stream.write(json.dumps(message).encode() + b"\n")
        self.stream.flush()
        line = self.stream.readline(8 * 1024 * 1024)
        require(line.endswith(b"\n"), f"{method}: missing or oversized reply")
        reply = json.loads(line)
        require(isinstance(reply, dict) and reply.get("id") == self.sequence, f"{method}: unexpected reply id")
        operation = params.get("command", method)
        require(reply.get("ok") is True, f"{operation}: {reply.get('error', 'no result')}")
        return reply.get("result")

    def authenticate(self, token, label):
        nonce = secrets.token_hex(32)
        challenge = self.call("auth.challenge", clientNonce=nonce)
        server_nonce = challenge["serverNonce"]
        require(len(server_nonce) == 64 and len(bytes.fromhex(server_nonce)) == 32, "unexpected challenge nonce")

        def proof(role):
            text = f"{label} {role}\n{nonce}\n{server_nonce}".encode("ascii")
            return hmac.new(token, text, hashlib.sha256).hexdigest()

        require(hmac.compare_digest(challenge["serverProof"], proof("server")),
                "the listener did not authenticate as the test app")
        self.call("auth", proof=proof("client"))

    def engine(self, identifier, **params):
        return self.call("engine.execute", command=identifier, params=params)


def free_loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_for_listener(port, process, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        require(process.poll() is None, f"desktop exited before opening control (exit {process.returncode})")
        try:
            return socket.create_connection(("127.0.0.1", port), timeout=12)
        except ConnectionRefusedError:
            time.sleep(0.05)
    raise Invalid("the desktop control listener was not ready")
