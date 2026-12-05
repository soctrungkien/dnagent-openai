"""Test proxy: parse danh sách, xoay vòng, failover, và đi thật qua proxy."""

from __future__ import annotations

import asyncio
import json
import socket
from urllib.parse import urlparse

import aiohttp
import pytest
from aiohttp import web

from dnagent.config import Settings
from dnagent.proxy import ProxyPool, ProxySpec, parse_proxy, parse_proxy_payload, socks_available
from dnagent.server import create_app
from dnagent.stats import Stats
from dnagent.upstream import Credentials, DNAgentClient, UpstreamError


# ---------------------------------------------------------------- parse


def test_parse_plain_host_port():
    spec = parse_proxy("1.2.3.4:8080")
    assert spec is not None
    assert (spec.scheme, spec.host, spec.port) == ("http", "1.2.3.4", 8080)
    assert spec.server_url == "http://1.2.3.4:8080"


def test_parse_host_port_user_pass():
    spec = parse_proxy("1.2.3.4:8080:user:secret")
    assert spec is not None
    assert (spec.username, spec.password) == ("user", "secret")
    assert spec.aiohttp_kwargs()["proxy"] == "http://1.2.3.4:8080"
    assert "secret" not in spec.masked()


def test_parse_url_forms():
    spec = parse_proxy("socks5://user:pw@proxy.example.com:1080")
    assert spec is not None and spec.is_socks
    assert spec.key == "socks5://user:pw@proxy.example.com:1080"
    assert spec.masked() == "socks5://user:***@proxy.example.com:1080"

    spec = parse_proxy("http://9.9.9.9:3128/some/path")
    assert spec is not None and (spec.host, spec.port) == ("9.9.9.9", 3128)

    spec = parse_proxy("user:pw@9.9.9.9:3128", default_scheme="socks4")
    assert spec is not None and spec.scheme == "socks4"
    assert (spec.username, spec.password) == ("user", "pw")


def test_parse_rejects_junk():
    for junk in ("", "   ", "# comment", "not-a-proxy", "1.2.3.4:99999", "host:0", ":8080"):
        assert parse_proxy(junk) is None


def test_parse_payload_json_variants():
    body = json.dumps(
        {
            "proxies": [
                {"ip": "1.1.1.1", "port": 8080},
                {"host": "2.2.2.2", "port": "3128", "username": "u", "password": "p"},
                {"proxy": "socks5://3.3.3.3:1080"},
                "4.4.4.4:8888",
            ]
        }
    )
    specs = parse_proxy_payload(body, source="test")
    keys = {spec.key for spec in specs}
    assert "http://1.1.1.1:8080" in keys
    assert "http://u:p@2.2.2.2:3128" in keys
    assert "socks5://3.3.3.3:1080" in keys
    assert "http://4.4.4.4:8888" in keys


def test_parse_payload_text_and_html():
    body = """
    # list proxy
    1.2.3.4:8080
    <div>5.6.7.8:3128</div>
    socks5://9.9.9.9:1080
    1.2.3.4:8080
    """
    specs = parse_proxy_payload(body, source="test")
    assert len(specs) == 3  # bỏ trùng, bỏ comment, bỏ thẻ html
    assert {spec.endpoint for spec in specs} == {"1.2.3.4:8080", "5.6.7.8:3128", "9.9.9.9:1080"}


# ---------------------------------------------------------------- chọn proxy


def _static_pool(*proxies: str, strategy: str = "sticky") -> ProxyPool:
    settings = Settings(
        proxy_mode="static",
        proxies=list(proxies),
        proxy_strategy=strategy,
        proxy_validate=False,
    )
    pool = ProxyPool(settings)
    pool.add(pool._inline_specs())
    return pool


async def test_sticky_keeps_same_proxy_per_session():
    pool = _static_pool("1.1.1.1:1", "2.2.2.2:2", "3.3.3.3:3")
    first = await pool.next_proxy("session-a")
    again = await pool.next_proxy("session-a")
    assert first is not None and first.key == again.key

    seen = {first.key}
    for fingerprint in ("session-b", "session-c", "session-d", "session-e"):
        spec = await pool.next_proxy(fingerprint)
        seen.add(spec.key)
    assert len(seen) > 1  # phiên khác có thể rơi vào proxy khác


async def test_round_robin_and_failover():
    pool = _static_pool("1.1.1.1:1", "2.2.2.2:2", strategy="round-robin")
    first = await pool.next_proxy("x")
    pool.report_fail(first, "chết")
    pool.report_fail(first, "chết")
    pool.report_fail(first, "chết")  # đủ ngưỡng -> cooldown
    second = await pool.next_proxy("x")
    assert second is not None and second.key != first.key

    third = await pool.next_proxy("x", exclude={first.key, second.key})
    assert third is None  # hết con sống


async def test_off_mode_means_direct():
    pool = ProxyPool(Settings(proxy_mode="off"))
    assert pool.enabled is False
    assert await pool.next_proxy("x") is None


async def test_attempts_appends_direct_fallback():
    settings = Settings(
        proxy_mode="static",
        proxies=[f"10.0.0.{i}:8080" for i in range(1, 6)],
        proxy_validate=False,
        proxy_tries=2,
        proxy_strategy="round-robin",
    )
    client = DNAgentClient(settings)
    await client.start()
    try:
        attempts = await client._attempts(Credentials(cookies={"dn_session": "s"}))
        assert len(attempts) == 3  # 2 proxy + đi trực tiếp
        assert attempts[-1] is None
    finally:
        await client.close()


async def test_attempts_without_fallback_raises():
    settings = Settings(
        proxy_mode="static",
        proxies=[],
        proxy_validate=False,
        proxy_fallback_direct=False,
    )
    client = DNAgentClient(settings)
    await client.start()
    try:
        with pytest.raises(UpstreamError) as err:
            await client._attempts(Credentials(cookies={"dn_session": "s"}))
        assert err.value.code == "proxy_unavailable"
    finally:
        await client.close()


# ---------------------------------------------------------------- hạ tầng test


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _read_chunked(reader: asyncio.StreamReader) -> bytes:
    data = b""
    while True:
        line = await reader.readuntil(b"\r\n")
        size = int(line.strip().split(b";")[0] or b"0", 16)
        if size == 0:
            await reader.readuntil(b"\r\n")
            return data
        data += await reader.readexactly(size)
        await reader.readuntil(b"\r\n")


class TinyProxy:
    """Proxy HTTP tối giản: nhận absolute-URI (http) và CONNECT (https)."""

    def __init__(self) -> None:
        self.hits = 0
        self.lines: list[str] = []
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def __aenter__(self) -> "TinyProxy":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            writer.close()
            return

        lines = head.split(b"\r\n")
        try:
            method, target, version = lines[0].split(b" ", 2)
        except ValueError:
            writer.close()
            return
        headers = [line for line in lines[1:] if line]
        self.hits += 1
        self.lines.append(lines[0].decode())

        if method == b"CONNECT":
            host, _, port = target.decode().partition(":")
            up_reader, up_writer = await asyncio.open_connection(host, int(port or 443))
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
            return

        url = urlparse(target.decode())
        length = 0
        chunked = False
        for header in headers:
            name, _, value = header.partition(b":")
            key = name.strip().lower()
            if key == b"content-length":
                length = int(value.strip() or 0)
            elif key == b"transfer-encoding" and b"chunked" in value.lower():
                chunked = True
        body = await _read_chunked(reader) if chunked else (
            await reader.readexactly(length) if length else b""
        )

        up_reader, up_writer = await asyncio.open_connection(url.hostname, url.port or 80)
        kept = [
            header
            for header in headers
            if header.split(b":")[0].strip().lower()
            not in (b"proxy-connection", b"connection", b"transfer-encoding", b"content-length")
        ]
        if body:
            kept.append(b"Content-Length: " + str(len(body)).encode())
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        request = (
            b" ".join([method, path.encode(), version])
            + b"\r\n"
            + b"\r\n".join(kept)
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        up_writer.write(request)
        await up_writer.drain()
        while chunk := await up_reader.read(65536):
            writer.write(chunk)
            await writer.drain()
        writer.close()
        up_writer.close()


class MockUpstream:
    """dn-agent giả: /api/auth/session + /api/chat."""

    def __init__(self) -> None:
        self.port = 0
        self.base = ""
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> "MockUpstream":
        app = web.Application()
        app.router.add_get("/api/auth/session", self.session)
        app.router.add_post("/api/chat", self.chat)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = site._server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._runner is not None
        await self._runner.cleanup()

    async def session(self, request: web.Request) -> web.Response:
        if "dn_session" not in request.headers.get("Cookie", ""):
            return web.json_response({"authenticated": False})
        response = web.json_response({"authenticated": True, "user": {"id": "u_1"}})
        response.headers.add("Set-Cookie", "dn_csrf=MINTED; Path=/")
        return response

    async def chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson; charset=utf-8"})
        await response.prepare(request)
        await response.write(b'{"type":"meta","conversationId":"c1"}\n')
        await response.write(json.dumps({"type": "delta", "text": body.get("content", "")}).encode() + b"\n")
        await response.write(b'{"type":"done"}\n')
        await response.write_eof()
        return response


# ---------------------------------------------------------------- đi thật qua proxy


async def test_request_really_goes_through_proxy():
    async with MockUpstream() as upstream, TinyProxy() as proxy:
        settings = Settings(
            base_url=upstream.base,
            proxy_mode="static",
            proxies=[f"127.0.0.1:{proxy.port}"],
            proxy_validate=False,
            proxy_strategy="sticky",
        )
        client = DNAgentClient(settings)
        await client.start()
        try:
            info = await client.session_info(Credentials(cookies={"dn_session": "demo"}))
            assert info["authenticated"] is True
            assert proxy.hits >= 1
            assert proxy.lines[0].startswith("GET http://")  # proxy nhận absolute URI

            events = [event async for event in client.chat_stream({"content": "xin chào"}, Credentials(cookies={"dn_session": "demo"}))]
            assert any(event.get("type") == "delta" for event in events)
            assert proxy.hits >= 2
        finally:
            await client.close()


async def test_dead_proxy_falls_back_to_direct():
    async with MockUpstream() as upstream:
        dead_port = _free_port()
        settings = Settings(
            base_url=upstream.base,
            proxy_mode="static",
            proxies=[f"127.0.0.1:{dead_port}"],
            proxy_validate=False,
            proxy_tries=1,
            proxy_fallback_direct=True,
        )
        client = DNAgentClient(settings)
        await client.start()
        try:
            info = await client.session_info(Credentials(cookies={"dn_session": "demo"}))
            assert info["authenticated"] is True
            health = client.proxies.snapshot()[0][1]
            assert health.fail >= 1
        finally:
            await client.close()


async def test_auto_list_fetch_and_refresh():
    """Chế độ auto: tải danh sách từ URL thật (server nội bộ) rồi dùng."""
    proxy_lines = "10.0.0.1:8001\nsocks5://10.0.0.2:1080\n10.0.0.3:8003\n10.0.0.3:8003\n"

    async def list_handler(request: web.Request) -> web.Response:
        return web.Response(text=proxy_lines)

    app = web.Application()
    app.router.add_get("/proxies.txt", list_handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]

    try:
        settings = Settings(
            proxy_mode="auto",
            proxy_lists=[f"http://127.0.0.1:{port}/proxies.txt"],
            proxy_validate=False,
        )
        pool = ProxyPool(settings)
        count = await pool.refresh(force=True)
        # 3 dòng khác nhau (bỏ dòng trùng); máy thiếu aiohttp-socks thì con socks5 bị bỏ
        expected = 3 if socks_available() else 2
        assert count == expected
        status = pool.status()
        assert status["mode"] == "auto"
        assert status["total"] == expected
        assert status["socks_support"] is socks_available()
        assert status["dropped_socks"] == (0 if socks_available() else 1)
        assert f"{expected} proxy" in status["sources"][f"http://127.0.0.1:{port}/proxies.txt"]

        spec = await pool.next_proxy("session-x")
        assert spec is not None
        assert spec.endpoint in {"10.0.0.1:8001", "10.0.0.2:1080", "10.0.0.3:8003"}
    finally:
        await runner.cleanup()


async def test_auto_list_from_local_file(tmp_path):
    path = tmp_path / "proxies.txt"
    path.write_text("1.1.1.1:3128\n2.2.2.2:3128\n", encoding="utf-8")
    pool = ProxyPool(
        Settings(proxy_mode="auto", proxy_lists=[str(path)], proxy_validate=False)
    )
    assert await pool.refresh(force=True) == 2
    assert pool.status()["total"] == 2


async def test_server_chat_through_proxy():
    """Đúng luồng thật: client gọi /v1/chat/completions -> bridge -> proxy -> upstream."""
    async with MockUpstream() as upstream, TinyProxy() as proxy:
        settings = Settings(
            base_url=upstream.base,
            proxy_mode="static",
            proxies=[f"127.0.0.1:{proxy.port}"],
            proxy_validate=False,
        )
        runner = web.AppRunner(create_app(settings, Stats()), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    headers={"Authorization": "Bearer demo"},
                    json={
                        "model": "dn-agent-flash",
                        "messages": [{"role": "user", "content": "xin chào qua proxy"}],
                    },
                ) as resp:
                    body = await resp.json()
                    assert resp.status == 200, body
            content = body["choices"][0]["message"]["content"]
            assert "xin chào qua proxy" in content
            assert proxy.hits >= 2  # session lấy CSRF + chat
        finally:
            await runner.cleanup()


async def test_socks_entries_skipped_without_library(tmp_path, monkeypatch):
    """Máy không cài aiohttp-socks: bỏ proxy socks, không làm sập pool, báo rõ số bị bỏ."""
    path = tmp_path / "mix.txt"
    path.write_text("1.2.3.4:8080\nsocks5://5.6.7.8:1080\n", encoding="utf-8")
    monkeypatch.setattr("dnagent.proxy.socks_available", lambda: False)

    settings = Settings(proxy_mode="auto", proxy_lists=[str(path)], proxy_validate=False)
    pool = ProxyPool(settings)
    count = await pool.refresh(force=True)

    assert count == 1
    status = pool.status()
    assert status["socks_support"] is False
    assert status["dropped_socks"] == 1
    assert "bỏ 1 socks" in status["sources"][str(path)]
    spec = await pool.next_proxy("s")
    assert spec is not None and not spec.is_socks
