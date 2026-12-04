"""Client gọi dn-agent: cookie phiên + /api/chat trả NDJSON."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from .config import FALLBACK_MODEL_INFO, Settings, parse_cookies

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FRIENDLY_ERRORS = {
    401: "Cookie dn_session không hợp lệ hoặc đã hết hạn. Lấy cookie mới từ trình duyệt rồi cập nhật lại.",
    403: "Bị từ chối (403). Thường là thiếu cookie dn_csrf hoặc phiên đã bị thu hồi.",
    429: "dn-agent đang giới hạn tần suất (429). Chờ một lát rồi thử lại.",
    404: "Không tìm thấy endpoint trên dn-agent.",
    502: "dn-agent trả lỗi 502 (backend tạm lỗi). Thử lại sau.",
    503: "dn-agent đang bảo trì hoặc quá tải (503).",
}


class UpstreamError(Exception):
    """Lỗi khi gọi dn-agent, mang theo mã HTTP để map sang OpenAI error."""

    def __init__(self, status: int, message: str, code: str = "upstream_error", raw: Any = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.raw = raw

    @classmethod
    def from_body(cls, status: int, body: str) -> "UpstreamError":
        code = "upstream_error"
        message = ""
        payload: Any = None

        text = (body or "").strip()
        if text.startswith("{") or text.startswith("["):
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None

        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or code)
                message = str(err.get("message") or "")
            elif isinstance(err, str):
                message = err
            message = message or str(payload.get("message") or "")

        if not message:
            if text and not text.lstrip().startswith("<"):
                message = text[:300]
            elif "<html" in text.lower():
                message = "dn-agent trả về trang HTML (có thể bị Cloudflare chặn)."
            else:
                message = FRIENDLY_ERRORS.get(status, f"dn-agent trả lỗi {status}.")

        if status == 403 and "csrf" in message.lower():
            message = "Thiếu/sai CSRF token. Dán thêm cookie dn_csrf (hoặc cả chuỗi cookie) rồi thử lại."
        elif status == 401:
            message = FRIENDLY_ERRORS[401]
        elif status in FRIENDLY_ERRORS and not payload:
            message = FRIENDLY_ERRORS[status]

        return cls(status, message, code, payload)


class DNAgentClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.cookies: dict[str, str] = parse_cookies(settings.cookie)
        self.csrf: str = (settings.csrf or self.cookies.get("dn_csrf") or "").strip()
        self._session: aiohttp.ClientSession | None = None

    # ---------- vòng đời ----------
    async def __aenter__(self) -> "DNAgentClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session and not self._session.closed:
            return
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15, sock_read=self.settings.timeout)
        connector = aiohttp.TCPConnector(
            limit=64,
            limit_per_host=32,
            ttl_dns_cache=600,  # giữ DNS, tránh phân giải lại mỗi request
            keepalive_timeout=120,  # giữ nóng kết nối TLS tới dn-agent
            enable_cleanup_closed=True,
        )
        self._session = aiohttp.ClientSession(
            timeout=timeout,
            trust_env=True,
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),  # tự quản cookie để không bị trùng
            read_bufsize=64 * 1024,
        )

    async def warmup(self) -> None:
        """Mở sẵn kết nối + TLS tới dn-agent để request đầu không phải bắt tay lại."""
        url = f"{self.settings.base_url.rstrip('/')}/api/status"
        try:
            async with self.session.get(
                url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=8)
            ) as resp:
                await resp.read()
        except Exception:  # noqa: BLE001 - warmup hỏng không được chặn server
            pass

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if not self._session or self._session.closed:
            raise RuntimeError("Client chưa start()")
        return self._session

    # ---------- header ----------
    def _headers(self, *, json_body: bool = False, ndjson: bool = False) -> dict[str, str]:
        base = self.settings.base_url.rstrip("/")
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
            "Origin": base,
            "Referer": base + "/",
            "Accept": "application/x-ndjson" if ndjson else "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        headers.update(self.settings.extra_headers or {})
        return headers

    def _absorb_cookies(self, resp: aiohttp.ClientResponse) -> None:
        for raw in resp.headers.getall("Set-Cookie", []):
            first = raw.split(";", 1)[0]
            name, sep, value = first.partition("=")
            name = name.strip()
            if sep and name in ("dn_session", "dn_csrf") and value:
                self.cookies[name] = value
                if name == "dn_csrf":
                    self.csrf = value

    # ---------- API ----------
    async def session_info(self) -> dict[str, Any]:
        url = f"{self.settings.base_url.rstrip('/')}/api/auth/session"
        async with self.session.get(url, headers=self._headers()) as resp:
            self._absorb_cookies(resp)
            body = await resp.text()
            if resp.status != 200:
                raise UpstreamError.from_body(resp.status, body)
            try:
                return json.loads(body)
            except ValueError:
                raise UpstreamError(resp.status, "Phản hồi phiên không phải JSON.", "bad_response") from None

    async def models(self) -> list[dict[str, Any]]:
        url = f"{self.settings.base_url.rstrip('/')}/api/models"
        async with self.session.get(url, headers=self._headers()) as resp:
            self._absorb_cookies(resp)
            body = await resp.text()
            if resp.status != 200:
                raise UpstreamError.from_body(resp.status, body)
            try:
                data = json.loads(body)
            except ValueError:
                return list(FALLBACK_MODEL_INFO)

        items = data.get("models") if isinstance(data, dict) else data
        if not isinstance(items, list):
            items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return list(FALLBACK_MODEL_INFO)

        out: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, str):
                out.append({"id": item})
            elif isinstance(item, dict):
                model_id = item.get("id") or item.get("slug") or item.get("name")
                if not model_id:
                    continue
                out.append(
                    {
                        "id": str(model_id),
                        "name": item.get("displayName") or item.get("name") or model_id,
                        "description": item.get("description") or "",
                        "allowed": item.get("allowed", True),
                    }
                )
        return out or list(FALLBACK_MODEL_INFO)

    async def chat_stream(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Gửi /api/chat, yield từng object NDJSON (meta/delta/done/error)."""
        url = self.settings.chat_url
        headers = self._headers(json_body=True, ndjson=True)
        async with self.session.post(url, json=payload, headers=headers) as resp:
            self._absorb_cookies(resp)
            if resp.status != 200:
                body = await resp.text()
                raise UpstreamError.from_body(resp.status, body)

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "json" in ctype and "ndjson" not in ctype:
                body = await resp.text()
                # Có server trả JSON một cục cho request không stream.
                try:
                    data = json.loads(body)
                except ValueError:
                    raise UpstreamError(502, "dn-agent trả dữ liệu không đọc được.", "bad_response") from None
                if isinstance(data, dict) and data.get("error"):
                    raise UpstreamError.from_body(200, body)
                yield data
                return

            if "html" in ctype:
                body = await resp.text()
                raise UpstreamError(502, "dn-agent trả trang HTML thay vì dữ liệu.", "bad_response", body[:500])

            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line in ("[DONE]", "done"):
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                etype = str(event.get("type") or event.get("event") or "").lower()
                if etype == "error":
                    message = str(event.get("message") or event.get("error") or "dn-agent báo lỗi.")
                    raise UpstreamError(
                        int(event.get("status") or 502), message, str(event.get("code") or "upstream_error")
                    )
                yield event


async def probe(settings: Settings) -> tuple[bool, dict[str, Any] | str]:
    """Kiểm tra cookie còn sống không. Trả (ok, session|thông báo lỗi)."""
    client = DNAgentClient(settings)
    try:
        await client.start()
        info = await client.session_info()
        return bool(info.get("authenticated")), info
    except UpstreamError as exc:
        return False, exc.message
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return False, f"Không kết nối được dn-agent: {exc.__class__.__name__}"
    finally:
        await client.close()
