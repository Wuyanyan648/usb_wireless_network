from __future__ import annotations

import socket
import threading
from pathlib import Path

from usbnic_host.config import Config
from usbnic_host.monitor import clash
from usbnic_host.monitor.clash import ClashEndpoint


def _serve_unix(path: Path, responses: list[bytes], captured: list[bytes]) -> None:
    """最小 Unix socket HTTP 服务：按顺序处理 len(responses) 个连接。"""
    ready = threading.Event()

    def worker() -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(4)
        ready.set()
        try:
            for response in responses:
                conn, _ = server.accept()
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1].strip())
                while len(body) < length:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    body += chunk
                captured.append(head + b"\r\n\r\n" + body)
                conn.sendall(response)
                conn.close()
        finally:
            server.close()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    ready.wait(2.0)


def _response(status: str, body: bytes = b"") -> bytes:
    return (
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body


def test_parse_http_response_handles_chunked_body() -> None:
    raw = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"7\r\n{\"meta\"\r\n6\r\n:true}\r\n0\r\n\r\n"
    )
    status, body = clash._parse_http_response(raw)
    assert status == 200
    assert body == b'{"meta":true}'


def test_unix_request_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "mihomo.sock"
    captured: list[bytes] = []
    _serve_unix(path, [_response("200 OK", b'{"version":"v1.19.33"}')], captured)
    endpoint = ClashEndpoint(socket_path=str(path))
    result = clash._unix_request(endpoint, "GET", "/version", None, {}, 2.0)
    assert result["ok"] is True
    assert result["data"] == {"version": "v1.19.33"}
    assert captured[0].startswith(b"GET /version HTTP/1.1")


def test_request_uses_unix_socket_and_sends_auth(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "mihomo.sock"
    captured: list[bytes] = []
    _serve_unix(path, [_response("204 No Content")], captured)
    endpoint = ClashEndpoint(socket_path=str(path), secret="test-secret")
    clash.reset_endpoint_cache()
    monkeypatch.setattr(clash, "resolve_endpoint", lambda config, force=False: endpoint)
    result = clash.request(
        Config(), "/configs", method="PATCH", payload={"tproxy-port": 7896}
    )

    assert result["ok"] is True
    assert b"Authorization: Bearer test-secret" in captured[0]
    assert b'"tproxy-port": 7896' in captured[0]


def test_resolve_endpoint_falls_back_to_socket(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "mihomo.sock"
    captured: list[bytes] = []
    _serve_unix(path, [_response("200 OK", b'{"meta":true}')], captured)
    tcp = ClashEndpoint(base="http://127.0.0.1:1")
    unix = ClashEndpoint(socket_path=str(path))
    monkeypatch.setattr(clash, "_candidate_endpoints", lambda config: [tcp, unix])
    clash.reset_endpoint_cache()
    found = clash.resolve_endpoint(Config(), force=True)
    assert found == unix
    # 命中缓存后不再重复探测
    calls = []
    monkeypatch.setattr(clash, "_probe", lambda endpoint, timeout=0.8: calls.append(endpoint) or True)
    assert clash.resolve_endpoint(Config()) == unix
    assert calls == []


def test_request_reports_missing_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(clash, "_candidate_endpoints", lambda config: [])
    clash.reset_endpoint_cache()
    result = clash.request(Config(), "/version")
    assert result["ok"] is False
    assert "控制口不可用" in result["error"]
