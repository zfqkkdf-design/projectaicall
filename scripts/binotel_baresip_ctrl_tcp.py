from __future__ import annotations

import argparse
import json
import socket
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4


def encode_netstring(payload: bytes) -> bytes:
    return str(len(payload)).encode("ascii") + b":" + payload + b","


def decode_netstring_from_socket(sock: socket.socket) -> bytes:
    length_bytes = bytearray()
    while True:
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("Socket closed while reading netstring length")
        if chunk == b":":
            break
        if chunk < b"0" or chunk > b"9":
            raise ValueError(f"Invalid netstring length byte: {chunk!r}")
        length_bytes.extend(chunk)
    if not length_bytes:
        raise ValueError("Empty netstring length")
    length = int(length_bytes.decode("ascii"))
    payload = bytearray()
    while len(payload) < length:
        chunk = sock.recv(length - len(payload))
        if not chunk:
            raise ConnectionError("Socket closed while reading netstring payload")
        payload.extend(chunk)
    trailer = sock.recv(1)
    if trailer != b",":
        raise ValueError(f"Invalid netstring trailer: {trailer!r}")
    return bytes(payload)


@dataclass
class CtrlTcpMessage:
    raw: dict[str, Any]

    @property
    def token(self) -> str | None:
        value = self.raw.get("token")
        return str(value) if value is not None else None

    @property
    def is_event(self) -> bool:
        return bool(self.raw.get("event"))


class BaresipCtrlTcpClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 4444, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None

    def connect(self) -> None:
        if self.sock is not None:
            return
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def recv_message(self) -> CtrlTcpMessage:
        if self.sock is None:
            raise RuntimeError("ctrl_tcp socket is not connected")
        payload = decode_netstring_from_socket(self.sock)
        return CtrlTcpMessage(json.loads(payload.decode("utf-8")))

    def send_command(self, command: str, params: str = "", token: str | None = None) -> CtrlTcpMessage:
        if self.sock is None:
            raise RuntimeError("ctrl_tcp socket is not connected")
        token = token or f"ctrl-{uuid4().hex[:12]}"
        payload = {
            "command": command,
            "params": params,
            "token": token,
        }
        self.sock.sendall(encode_netstring(json.dumps(payload).encode("utf-8")))
        deadline = time.time() + float(self.timeout or 0.0)
        while True:
            try:
                message = self.recv_message()
            except socket.timeout:
                if self.timeout and time.time() >= deadline:
                    raise TimeoutError(f"ctrl_tcp timeout waiting response token={token} command={command}")
                continue
            if message.token == token:
                return message

    def collect_messages(self, listen_seconds: float) -> list[CtrlTcpMessage]:
        if self.sock is None:
            raise RuntimeError("ctrl_tcp socket is not connected")
        deadline = time.time() + listen_seconds
        messages: list[CtrlTcpMessage] = []
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            self.sock.settimeout(remaining)
            try:
                messages.append(self.recv_message())
            except (socket.timeout, ConnectionError, OSError):
                break
        return messages

    def __enter__(self) -> "BaresipCtrlTcpClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Send commands to baresip ctrl_tcp and optionally listen for events.")
    parser.add_argument("--host", default="127.0.0.1", help="ctrl_tcp host")
    parser.add_argument("--port", type=int, default=4444, help="ctrl_tcp port")
    parser.add_argument("--command", default=None, help="Command name, e.g. reginfo, dial, mute")
    parser.add_argument("--params", default="", help="Command params string")
    parser.add_argument("--listen-seconds", type=float, default=0.0, help="Collect extra messages after command")
    parser.add_argument("--timeout", type=float, default=5.0, help="Socket timeout")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    payload: dict[str, Any] = {"host": args.host, "port": args.port}
    with BaresipCtrlTcpClient(args.host, args.port, timeout=args.timeout) as client:
        if args.command:
            response = client.send_command(args.command, args.params)
            payload["response"] = response.raw
        if args.listen_seconds > 0:
            payload["messages"] = [message.raw for message in client.collect_messages(args.listen_seconds)]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
