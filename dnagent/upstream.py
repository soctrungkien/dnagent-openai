"""Client gọi dn-agent: cookie phiên (lấy từ API key client gửi) + NDJSON."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .config import FALLBACK_MODEL_INFO, Settings, parse_cookies
from .proxy import ProxyPool, ProxySpec, socks_connector

CHALLENGE_MARKERS = (
    "just a moment",
    "challenge-platform",
    "cf-challenge",
    "turnstile",
    "cf-mitigated",
    "attention required",
)

FRIENDLY_ERRORS = {
    401: "Cookie dn_session không hợp lệ hoặc đã hết hạn. Lấy cookie mới từ trình duyệt rồi cập nhật lại.",
    403: "Bị từ chối (403). Thường là thiếu cookie dn_csrf hoặc phiên đã bị thu hồi.",
    429: "dn-agent đang giới hạn tần suất (429). Chờ một lát rồi thử lại.",
    404: "Không tìm thấy endpoint trên dn-agent.",
    502: "dn-agent trả lỗi 502 (backend tạm lỗi). Thử lại sau.",
    503: "dn-agent đang bảo trì hoặc quá tải (503).",
}


@dataclass
class Credentials:
    """Thông tin xác thực cho một request, tách biệt hoàn toàn giữa các client."""

    cookies: dict[str, str] = field(default_factory=dict)
    csrf: str = ""
    user_agent: str = ""
    turnstile_token: str = ""
    use_base: bool = False  # True: dùng cookie lưu trong cấu hình (static/none)

    @property
    def session(self) -> str:
        return self.cookies.get("dn_session", "")

    @property
    def fingerprint(self) -> str:
        """Khoá ngắn để tách cache hội thoại/model giữa các phiên khác nhau."""
        if not self.session:
            return "default"
        return hashlib.sha256(self.session.encode("utf-8")).hexdigest()[:16]


class UpstreamError(Exception):
    """Lỗi khi gọi dn-agent, mang theo mã HTTP để map sang OpenAI error."""

    def __init__(self, status: int, message: str, code: str = "upstream_error", raw: Any = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.raw = raw

    @classmethod
    def from_body(cls, status: int, body: str, *, challenge: bool = False) -> "UpstreamError":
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

        if challenge:
            return cls(
                status,
                "dn-agent đang chặn bằng Cloudflare/Turnstile. "
                "Bật solver hoặc dùng cookie/cf_clearance hợp lệ.",
                "cloudflare_challenge",
                text[:500],
            )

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


def _looks_like_challenge(status: int, headers: Any, body: str) -> bool:
    if status not in (403, 429, 503):
        return False
    if headers.get("cf-mitigated"):
        return True
    lowered = (body or "")[:4000].lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


class DNAgentClient:
    # CSRF của dn-agent sống theo phiên; giữ lại để không phải bắt tay lại mỗi request.
    csrf_ttl = 30 * 60

    def __init__(self, settings: Settings):
        self.settings = settings
        self.base_cookies: dict[str, str] = parse_cookies(settings.cookie)
        self.base_csrf: str = (settings.csrf or self.base_cookies.get("dn_csrf") or "").strip()
        self._session: aiohttp.ClientSession | None = None
        # fingerprint phiên -> (hết hạn, csrf) và phiên -> cookie cập nhật từ upstream
        self._csrf_cache: dict[str, tuple[float, str]] = {}
        self._cookie_cache: dict[str, dict[str, str]] = {}
        self._base_csrf_tried = False
        # Proxy: pool tự tải danh sách + xoay vòng; session riêng cho socks.
        self.proxies = ProxyPool(settings)
        self._socks_sessions: dict[str, aiohttp.ClientSession] = {}

    # ---------- vòng đời ----------
    async def __aenter__(self) -> "DNAgentClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session and not self._session.closed:
            return
        timeout = aiohttp.ClientTimeout(
            total=None, connect=15, sock_connect=15, sock_read=self.settings.timeout
        )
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
        await self.proxies.start()

    async def warmup(self) -> None:
        """Mở sẵn kết nối + TLS tới dn-agent để request đầu không phải bắt tay lại."""
        url = f"{self.settings.base_url.rstrip('/')}/api/status"
        try:
            attempts = await self._attempts()
            proxy = attempts[0] if attempts else None
            async with self._request_cm(
                proxy,
                "GET",
                url,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                await resp.read()
        except Exception:  # noqa: BLE001 - warmup hỏng không được chặn server
            pass

    async def close(self) -> None:
        await self.proxies.stop()
        for session in list(self._socks_sessions.values()):
            if not session.closed:
                await session.close()
        self._socks_sessions.clear()
        if self._session and not self._session.closed:
            await self._session.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if not self._session or self._session.closed:
            raise RuntimeError("Client chưa start()")
        return self._session

    # ---------- proxy / transport ----------
    def _socks_session(self, proxy: ProxySpec) -> aiohttp.ClientSession:
        """Session riêng cho socks4/5 (aiohttp chỉ nhận socks qua connector)."""
        session = self._socks_sessions.get(proxy.key)
        if session and not session.closed:
            return session
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=None, connect=15, sock_connect=15, sock_read=self.settings.timeout
            ),
            connector=socks_connector(proxy),
            cookie_jar=aiohttp.DummyCookieJar(),
            read_bufsize=64 * 1024,
        )
        while len(self._socks_sessions) >= 16:  # giữ tối đa 16 session socks
            _, oldest = self._socks_sessions.popitem()
            if not oldest.closed:
                asyncio.get_running_loop().create_task(oldest.close())
        self._socks_sessions[proxy.key] = session
        return session

    def _request_cm(self, proxy: ProxySpec | None, method: str, url: str, **kwargs: Any) -> Any:
        """Mở request đi qua proxy đã chọn (None = trực tiếp)."""
        if proxy is not None and proxy.is_socks:
            return self._socks_session(proxy).request(method, url, **kwargs)
        extra = proxy.aiohttp_kwargs() if proxy is not None else {}
        return self.session.request(method, url, **extra, **kwargs)

    async def _attempts(self, creds: Credentials | None = None) -> list[ProxySpec | None]:
        """Danh sách proxy sẽ thử cho request này, kèm bước đi trực tiếp nếu được phép."""
        if not self.proxies.enabled:
            return [None]

        fingerprint = creds.fingerprint if creds else ""
        out: list[ProxySpec | None] = []
        tried: set[str] = set()
        for _ in range(self.settings.proxy_tries):
            proxy = await self.proxies.next_proxy(fingerprint, tried)
            if proxy is None:
                break
            tried.add(proxy.key)
            out.append(proxy)

        if not out and not self.settings.proxy_fallback_direct:
            raise UpstreamError(
                502,
                "Không có proxy nào sống. Sửa danh sách proxy hoặc bật đi trực tiếp.",
                "proxy_unavailable",
            )
        if self.settings.proxy_fallback_direct:
            out.append(None)
        return out

    async def _http_get(
        self, url: str, creds: Credentials | None = None, *, timeout: float | None = None
    ) -> tuple[int, Any, str]:
        """GET có xoay proxy: proxy chết thì nhảy con khác, cuối cùng mới đi trực tiếp."""
        attempts = await self._attempts(creds)
        last_exc: BaseException | None = None
        for proxy in attempts:
            try:
                async with self._request_cm(
                    proxy,
                    "GET",
                    url,
                    headers=self._headers(creds),
                    timeout=aiohttp.ClientTimeout(total=timeout or max(20.0, self.settings.proxy_timeout * 4)),
                ) as resp:
                    self._absorb_cookies(resp, creds)
                    body = await resp.text()
                    if proxy is not None:
                        if resp.status == 407:
                            self.proxies.report_fail(proxy, "HTTP 407 (proxy cần xác thực)")
                            continue
                        if resp.status in (502, 503, 504):
                            self.proxies.report_fail(proxy, f"HTTP {resp.status}")
                        else:
                            self.proxies.report_ok(proxy)
                    return resp.status, resp.headers, body
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if proxy is None:
                    raise
                self.proxies.report_fail(proxy, exc.__class__.__name__)
                last_exc = exc
                continue
        raise UpstreamError(
            502, "Không kết nối được tới dn-agent qua proxy nào.", "proxy_error"
        ) from last_exc

    # ---------- header ----------
    def _headers(
        self,
        creds: Credentials | None = None,
        *,
        json_body: bool = False,
        ndjson: bool = False,
    ) -> dict[str, str]:
        base = self.settings.base_url.rstrip("/")
        ua = (creds.user_agent if creds and creds.user_agent else "") or self.settings.user_agent
        headers = {
            "User-Agent": ua,
            "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
            "Origin": base,
            "Referer": base + "/",
            "Accept": "application/x-ndjson" if ndjson else "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"

        use_base = creds is None or creds.use_base
        cookies = dict(self.base_cookies) if use_base else {}
        if creds and creds.cookies:
            cookies.update(creds.cookies)

        csrf = ""
        if creds is not None:
            csrf = creds.csrf or creds.cookies.get("dn_csrf", "")
        if not csrf and use_base:
            csrf = self.base_csrf
        if not csrf:
            csrf = cookies.get("dn_csrf", "")

        # dn-agent kiểm tra CSRF kiểu double-submit: phải có cookie dn_csrf VÀ header
        # X-CSRF-Token cùng giá trị. Chỉ gửi header mà thiếu cookie là bị 403.
        if csrf:
            cookies.setdefault("dn_csrf", csrf)

        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if csrf:
            headers["X-CSRF-Token"] = csrf

        if creds and creds.turnstile_token:
            # Gửi ở cả hai tên header để hợp với nhiều cách kiểm tra khác nhau.
            headers["cf-turnstile-response"] = creds.turnstile_token
            headers["X-Turnstile-Token"] = creds.turnstile_token

        headers.update(self.settings.extra_headers or {})
        return headers

    def _absorb_cookies(self, resp: aiohttp.ClientResponse, creds: Credentials | None = None) -> None:
        per_session = creds is not None and not creds.use_base
        if creds is None or creds.use_base:
            target = self.base_cookies
        else:
            target = creds.cookies
        for raw in resp.headers.getall("Set-Cookie", []):
            first = raw.split(";", 1)[0]
            name, sep, value = first.partition("=")
            name = name.strip()
            if sep and name in ("dn_session", "dn_csrf", "cf_clearance") and value:
                target[name] = value
                if per_session and creds is not None:
                    # Giữ lại cho request sau: dn-agent có thể xoay cookie giữa chừng.
                    store = self._cookie_cache.setdefault(creds.fingerprint, {})
                    store[name] = value
                    self._prune_caches()
                if name == "dn_csrf" and creds is not None:
                    creds.csrf = value
                    if per_session:
                        self._csrf_cache[creds.fingerprint] = (
                            time.time() + self.csrf_ttl,
                            value,
                        )
                elif name == "dn_csrf":
                    self.base_csrf = value

    # ---------- cache phiên ----------
    max_sessions = 2048

    def _prune_caches(self) -> None:
        while len(self._csrf_cache) > self.max_sessions:
            self._csrf_cache.pop(next(iter(self._csrf_cache)), None)
        while len(self._cookie_cache) > self.max_sessions:
            self._cookie_cache.pop(next(iter(self._cookie_cache)), None)

    # ---------- API ----------
    async def prepare(self, creds: Credentials | None) -> Credentials:
        """Chuẩn bị cookie + CSRF cho request.

        Chế độ passthrough chỉ nhận được dn_session từ API key, nhưng dn-agent còn
        đòi cookie dn_csrf khớp header X-CSRF-Token. Ở đây tự xin dn_csrf cho phiên
        đó (qua /api/auth/session) rồi nhớ lại, thay vì bắt người dùng dán tay.
        """
        if creds is None:
            creds = Credentials(use_base=True)

        if creds.use_base:
            if not creds.csrf:
                creds.csrf = self.base_csrf or self.base_cookies.get("dn_csrf", "")
            if not creds.csrf and not self._base_csrf_tried:
                # Config chỉ lưu mỗi dn_session: tự xin dn_csrf một lần cho cả tiến trình.
                self._base_csrf_tried = True
                creds.csrf = await self._fetch_csrf(creds)
                self.base_csrf = creds.csrf
            if creds.csrf:
                creds.cookies.setdefault("dn_csrf", creds.csrf)
            return creds

        fp = creds.fingerprint
        for name, value in self._cookie_cache.get(fp, {}).items():
            creds.cookies.setdefault(name, value)

        csrf = creds.csrf or creds.cookies.get("dn_csrf", "")
        if not csrf:
            cached = self._csrf_cache.get(fp)
            if cached and cached[0] > time.time():
                csrf = cached[1]
        if not csrf:
            csrf = await self._fetch_csrf(creds)

        creds.csrf = csrf
        if csrf:
            creds.cookies.setdefault("dn_csrf", csrf)
        return creds

    async def _fetch_csrf(self, creds: Credentials) -> str:
        """Lấy dn_csrf: ưu tiên Set-Cookie server phát, không có thì tự phát."""
        csrf = ""
        try:
            await self.session_info(creds)
            csrf = creds.csrf or creds.cookies.get("dn_csrf", "")
            if not csrf and creds.use_base:
                csrf = self.base_csrf or self.base_cookies.get("dn_csrf", "")
        except (UpstreamError, aiohttp.ClientError, asyncio.TimeoutError):
            csrf = ""
        if not csrf:
            # Server không phát: tự tạo, gửi cả cookie lẫn header cùng giá trị để
            # qua kiểu kiểm tra double-submit.
            csrf = secrets.token_urlsafe(18)
        self._csrf_cache[creds.fingerprint] = (time.time() + self.csrf_ttl, csrf)
        store = self._cookie_cache.setdefault(creds.fingerprint, {})
        store["dn_csrf"] = csrf
        self._prune_caches()
        return csrf

    async def refresh_csrf(self, creds: Credentials) -> str:
        """CSRF cũ bị từ chối: bỏ cache và xin lại (gọi khi gặp 403 csrf)."""
        if creds.use_base:
            self.base_csrf = ""
            self.base_cookies.pop("dn_csrf", None)
            creds.cookies.pop("dn_csrf", None)
            creds.csrf = ""
            self._base_csrf_tried = False
            creds = await self.prepare(creds)
            return creds.csrf
        self._csrf_cache.pop(creds.fingerprint, None)
        self._cookie_cache.get(creds.fingerprint, {}).pop("dn_csrf", None)
        creds.cookies.pop("dn_csrf", None)
        creds.csrf = ""
        creds = await self.prepare(creds)
        return creds.csrf

    async def session_info(self, creds: Credentials | None = None) -> dict[str, Any]:
        url = f"{self.settings.base_url.rstrip('/')}/api/auth/session"
        status, headers, body = await self._http_get(url, creds)
        if status != 200:
            raise UpstreamError.from_body(
                status, body, challenge=_looks_like_challenge(status, headers, body)
            )
        try:
            return json.loads(body)
        except ValueError:
            raise UpstreamError(status, "Phản hồi phiên không phải JSON.", "bad_response") from None

    async def models(self, creds: Credentials | None = None) -> list[dict[str, Any]]:
        url = f"{self.settings.base_url.rstrip('/')}/api/models"
        status, headers, body = await self._http_get(url, creds)
        if status != 200:
            raise UpstreamError.from_body(
                status, body, challenge=_looks_like_challenge(status, headers, body)
            )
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

    async def _iter_events(self, resp: aiohttp.ClientResponse) -> AsyncIterator[dict[str, Any]]:
        """Đọc NDJSON từ một response đã mở."""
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
            raise UpstreamError(
                502,
                "dn-agent trả trang HTML thay vì dữ liệu.",
                "bad_response",
                body[:500],
            )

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
                    int(event.get("status") or 502),
                    message,
                    str(event.get("code") or "upstream_error"),
                )
            yield event

    async def chat_stream(
        self, payload: dict[str, Any], creds: Credentials | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Gửi /api/chat, yield từng object NDJSON (meta/delta/done/error).

        Proxy chết giữa lúc mở kết nối thì nhảy sang proxy kế tiếp; đã trả được
        chữ nào rồi thì không thử lại để client không nhận trùng nội dung.
        """
        url = self.settings.chat_url
        headers = self._headers(creds, json_body=True, ndjson=True)
        attempts = await self._attempts(creds)
        yielded = False
        last_exc: BaseException | None = None

        for proxy in attempts:
            try:
                async with self._request_cm(
                    proxy,
                    "POST",
                    url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(
                        total=None, connect=15, sock_connect=15, sock_read=self.settings.timeout
                    ),
                ) as resp:
                    self._absorb_cookies(resp, creds)
                    if proxy is not None:
                        if resp.status == 407:
                            self.proxies.report_fail(proxy, "HTTP 407 (proxy cần xác thực)")
                            continue
                        if resp.status in (502, 503, 504):
                            self.proxies.report_fail(proxy, f"HTTP {resp.status}")
                        else:
                            self.proxies.report_ok(proxy)
                    if resp.status != 200:
                        body = await resp.text()
                        raise UpstreamError.from_body(
                            resp.status,
                            body,
                            challenge=_looks_like_challenge(resp.status, resp.headers, body),
                        )

                    async for event in self._iter_events(resp):
                        yielded = True
                        yield event
                return
            except UpstreamError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if proxy is None or yielded:
                    raise UpstreamError(
                        504,
                        "dn-agent không phản hồi kịp. Kiểm tra mạng/proxy rồi thử lại.",
                        "upstream_timeout",
                    ) from exc
                self.proxies.report_fail(proxy, exc.__class__.__name__)
                last_exc = exc
                continue

        raise UpstreamError(
            502, "Không kết nối được tới dn-agent qua proxy nào.", "proxy_error"
        ) from last_exc


async def probe(
    settings: Settings, creds: Credentials | None = None
) -> tuple[bool, dict[str, Any] | str]:
    """Kiểm tra cookie còn sống không. Trả (ok, session|thông báo lỗi)."""
    client = DNAgentClient(settings)
    try:
        await client.start()
        info = await client.session_info(creds)
        return bool(info.get("authenticated")), info
    except UpstreamError as exc:
        return False, exc.message
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return False, f"Không kết nối được dn-agent: {exc.__class__.__name__}"
    finally:
        await client.close()
