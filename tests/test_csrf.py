"""Test luồng API: CSRF của dn-agent và cách đọc API key."""

from __future__ import annotations

import asyncio

from aiohttp import web

from dnagent.config import Settings, cookies_from_token
from dnagent.upstream import Credentials, DNAgentClient


def test_raw_session_value_with_padding_is_not_parsed_as_cookie_string():
    # dn_session có thể kết thúc bằng '=' -> trước đây bị coi là "tên=giá trị" rồi 401.
    assert cookies_from_token("eyJhbGciOiJIUzI1NiJ9.abc.sig==") == {
        "dn_session": "eyJhbGciOiJIUzI1NiJ9.abc.sig=="
    }
    assert cookies_from_token("dn_session=abc; dn_csrf=xyz") == {
        "dn_session": "abc",
        "dn_csrf": "xyz",
    }
    assert cookies_from_token("dn_session=abc") == {"dn_session": "abc"}
    assert cookies_from_token("  abc  ") == {"dn_session": "abc"}


def test_prepare_keeps_csrf_client_already_sent():
    async def go() -> None:
        client = DNAgentClient(Settings(base_url="http://127.0.0.1:1"))
        creds = await client.prepare(Credentials(cookies={"dn_session": "s", "dn_csrf": "c"}))
        assert creds.csrf == "c"
        headers = client._headers(creds)
        assert headers["Cookie"] == "dn_session=s; dn_csrf=c"
        assert headers["X-CSRF-Token"] == "c"

    asyncio.run(go())


def test_prepare_bootstraps_csrf_from_set_cookie():
    async def go() -> None:
        async def session(request: web.Request) -> web.Response:
            resp = web.json_response({"authenticated": True})
            resp.headers.add("Set-Cookie", "dn_csrf=FROM-SERVER; Path=/; SameSite=Lax")
            return resp

        app = web.Application()
        app.router.add_get("/api/auth/session", session)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        client = DNAgentClient(Settings(base_url=f"http://127.0.0.1:{port}"))
        await client.start()
        try:
            creds = await client.prepare(Credentials(cookies={"dn_session": "s"}))
            assert creds.csrf == "FROM-SERVER"
            headers = client._headers(creds)
            assert "dn_csrf=FROM-SERVER" in headers["Cookie"]
            assert headers["X-CSRF-Token"] == "FROM-SERVER"

            # Lần sau dùng cache của phiên: cùng giá trị, không phải xin lại.
            again = await client.prepare(Credentials(cookies={"dn_session": "s"}))
            assert again.csrf == "FROM-SERVER"
        finally:
            await client.close()
            await runner.cleanup()

    asyncio.run(go())


def test_prepare_mints_csrf_when_upstream_unreachable():
    async def go() -> None:
        client = DNAgentClient(Settings(base_url="http://127.0.0.1:1", timeout=2))
        await client.start()
        try:
            creds = await client.prepare(Credentials(cookies={"dn_session": "s"}))
            assert creds.csrf, "phải tự sinh csrf để không bị 403 vì thiếu cookie"
            headers = client._headers(creds)
            assert headers["X-CSRF-Token"] == creds.csrf
            assert f"dn_csrf={creds.csrf}" in headers["Cookie"]
        finally:
            await client.close()

    asyncio.run(go())


def test_refresh_csrf_drops_cached_token():
    async def go() -> None:
        client = DNAgentClient(Settings(base_url="http://127.0.0.1:1", timeout=2))
        await client.start()
        try:
            creds = await client.prepare(Credentials(cookies={"dn_session": "s"}))
            first = creds.csrf
            new = await client.refresh_csrf(creds)
            assert new and creds.csrf == new
            assert f"dn_csrf={new}" in client._headers(creds)["Cookie"]
            assert first  # sanity
        finally:
            await client.close()

    asyncio.run(go())
