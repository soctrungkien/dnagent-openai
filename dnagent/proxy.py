"""Proxy: đọc danh sách (URL/file/chuỗi dán tay), kiểm tra sống, xoay vòng, tự làm mới.

Hai kiểu dùng:

* **static** — chỉ vài proxy cố định trong cấu hình.
* **auto** — tự tải danh sách từ một hay nhiều nguồn (API JSON, file txt, file local),
  lọc proxy sống rồi luân phiên cho từng phiên. Hết hạn thì tự tải + kiểm tra lại.

Proxy được chọn theo *phiên* (băm cookie dn_session) chứ không đổi mỗi request, để
dn-agent không thấy một hội thoại nhảy IP liên tục; khi proxy chết mới nhảy sang con khác.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import aiohttp

DEFAULT_TEST_URL = "https://api.ipify.org?format=json"

_SCHEME_ALIASES = {
    "socks": "socks5",
    "socks5h": "socks5",
    "socks5-hostname": "socks5",
    "socks4a": "socks4",
    "http-proxy": "http",
    "https-proxy": "https",
    "proxy": "http",
}
_SUPPORTED_SCHEMES = {"http", "https", "socks4", "socks5"}

_HOST_RE = re.compile(r"^(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9._-]+)$")
_URL_RE = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://"
    r"(?:(?P<user>[^:@/]*)(?::(?P<pass>[^@/]*))?@)?"
    r"(?P<host>\[[^\]]+\]|[^:/?#]+)"
    r"(?::(?P<port>\d{1,5}))?"
    r"(?P<rest>[/?#].*)?$"
)
_TAG_RE = re.compile(r"<[^>]+>")
_FIELD_HOST = ("ip", "host", "address", "hostname", "server", "addr")
_FIELD_PORT = ("port", "proxy_port", "socks_port")
_FIELD_USER = ("username", "user", "login", "auth_user", "userid")
_FIELD_PASS = ("password", "pass", "pwd", "auth_pass", "passwd")
_FIELD_SCHEME = ("type", "protocol", "scheme", "proxy_type", "kind")
_FIELD_URL = ("proxy", "url", "proxy_url", "address_url")


# ---------------------------------------------------------------- kiểu dữ liệu


@dataclass(frozen=True)
class ProxySpec:
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""
    source: str = ""

    @property
    def key(self) -> str:
        auth = f"{self.username}:{self.password}@" if self.username or self.password else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def server_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def endpoint(self) -> str:
        """host:port — dạng hay gặp trong list proxy."""
        return f"{self.host}:{self.port}"

    @property
    def is_socks(self) -> bool:
        return self.scheme.startswith("socks")

    @property
    def needs_auth(self) -> bool:
        return bool(self.username or self.password)

    def masked(self) -> str:
        auth = f"{self.username}:***@" if self.needs_auth else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    def aiohttp_kwargs(self) -> dict[str, Any]:
        """Tham số cho aiohttp — chỉ dùng được với proxy http/https."""
        kwargs: dict[str, Any] = {"proxy": self.server_url}
        if self.needs_auth:
            kwargs["proxy_auth"] = aiohttp.BasicAuth(self.username, self.password)
        return kwargs

    def __str__(self) -> str:  # in ra log, không lộ mật khẩu
        return self.masked()


@dataclass
class ProxyHealth:
    ok: int = 0
    fail: int = 0
    latency: float = 0.0
    dead: bool = False
    cooldown_until: float = 0.0
    last_error: str = ""

    def usable(self, now: float) -> bool:
        return not self.dead and self.cooldown_until <= now


# ---------------------------------------------------------------- parse


def _clean(raw: str) -> str:
    text = (raw or "").strip().strip("\r")
    if "<" in text:  # list dán từ trang web
        text = _TAG_RE.sub(" ", text)
    text = text.strip().strip("\"'`,;|").strip()
    return text


def _norm_scheme(value: str, *, default: str = "http") -> str:
    scheme = (value or "").strip().lower()
    scheme = _SCHEME_ALIASES.get(scheme, scheme)
    return scheme if scheme in _SUPPORTED_SCHEMES else default


def _port(value: Any) -> int | None:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _host(value: Any) -> str:
    host = str(value or "").strip().strip("[]")
    if not host or " " in host or not _HOST_RE.match(f"[{host}]" if ":" in host else host):
        return ""
    return host


def parse_proxy(raw: str, *, source: str = "", default_scheme: str = "http") -> ProxySpec | None:
    """Một dòng proxy -> ProxySpec.

    Nhận: ``1.2.3.4:8080`` · ``socks5://1.2.3.4:1080`` · ``user:pass@1.2.3.4:8080``
    · ``1.2.3.4:8080:user:pass`` · ``socks5://user:pass@host:1080``.
    """
    text = _clean(raw)
    if not text or text.startswith("#") or text.startswith("//"):
        return None

    # URL đầy đủ (có scheme, có thể kèm user:pass và path)
    match = _URL_RE.match(text)
    if match and "://" in text:
        scheme = _norm_scheme(match.group("scheme"), default=default_scheme)
        host = _host(match.group("host"))
        port = _port(match.group("port"))
        if not host:
            return None
        if port is None:
            port = {"http": 8080, "https": 8080, "socks4": 1080, "socks5": 1080}[scheme]
        return ProxySpec(scheme, host, port, match.group("user") or "", match.group("pass") or "", source)

    # user:pass@host:port
    if "@" in text:
        creds, _, hostpart = text.rpartition("@")
        user, _, password = creds.partition(":")
        match = _URL_RE.match(f"http://{hostpart}") or re.match(r"^(?P<host>[^:]+):(?P<port>\d{1,5})$", hostpart)
        if not match:
            return None
        host = _host(match.group("host"))
        port = _port(match.group("port"))
        if not host or port is None:
            return None
        return ProxySpec(default_scheme, host, port, user, password, source)

    # host:port | host:port:user:pass
    parts = [p.strip() for p in text.split(":") if p.strip() != ""]
    if len(parts) < 2:
        return None
    host = _host(parts[0])
    port = _port(parts[1])
    if not host or port is None:
        return None
    user = parts[2] if len(parts) > 2 else ""
    password = parts[3] if len(parts) > 3 else ""
    return ProxySpec(default_scheme, host, port, user, password, source)


def _spec_from_mapping(item: dict[str, Any], *, source: str = "") -> ProxySpec | None:
    url_field = next((item[k] for k in _FIELD_URL if isinstance(item.get(k), str) and item.get(k)), "")
    scheme = ""
    for key in _FIELD_SCHEME:
        if isinstance(item.get(key), str) and item.get(key):
            scheme = _norm_scheme(str(item[key]))
            break

    if isinstance(url_field, str) and "://" in url_field:
        return parse_proxy(url_field, source=source)

    host = ""
    for key in _FIELD_HOST:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            host = _host(value)
            if host:
                break
    if not host and isinstance(url_field, str):
        parsed = parse_proxy(url_field, source=source, default_scheme=scheme or "http")
        return parsed

    port = None
    for key in _FIELD_PORT:
        port = _port(item.get(key))
        if port:
            break
    if not host or not port:
        return None

    user = next((str(item[k]) for k in _FIELD_USER if item.get(k)), "")
    password = next((str(item[k]) for k in _FIELD_PASS if item.get(k)), "")
    return ProxySpec(scheme or "http", host, port, user, password, source)


def _iter_json_items(payload: Any) -> Iterable[Any]:
    if isinstance(payload, list):
        yield from payload
    elif isinstance(payload, dict):
        for key in ("proxies", "data", "results", "result", "list", "items", "proxyList"):
            value = payload.get(key)
            if isinstance(value, (list, dict)):
                yield from _iter_json_items(value)
                return
        yield payload


def parse_proxy_payload(body: str, *, source: str = "", default_scheme: str = "http") -> list[ProxySpec]:
    """Toàn bộ nội dung một nguồn (JSON / txt / html) -> danh sách proxy."""
    text = (body or "").strip()
    if not text:
        return []

    specs: list[ProxySpec] = []
    seen: set[str] = set()

    def _keep(spec: ProxySpec | None) -> None:
        if spec and spec.key not in seen:
            seen.add(spec.key)
            specs.append(spec)

    if text[0] in "[{":
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if payload is not None:
            for item in _iter_json_items(payload):
                if isinstance(item, dict):
                    spec = _spec_from_mapping(item, source=source)
                elif isinstance(item, str):
                    spec = parse_proxy(item, source=source, default_scheme=default_scheme)
                else:
                    spec = None
                _keep(spec)
            return specs

    for line in text.splitlines():
        line = _clean(line)
        if not line:
            continue
        spec = parse_proxy(line, source=source, default_scheme=default_scheme)
        if spec:
            _keep(spec)
            continue
        # "1.2.3.4,8080" / "host 8080" / "host:8080,user:pass"
        for token in re.split(r"[\s,;|]+", line):
            _keep(parse_proxy(token, source=source, default_scheme=default_scheme))
    return specs


# ---------------------------------------------------------------- kiểm tra


def socks_connector(proxy: ProxySpec) -> Any:
    """Connector cho socks4/5. Cần ``aiohttp-socks``."""
    from aiohttp_socks import ProxyConnector  # import muộn: không bắt buộc khi chỉ dùng http proxy

    return ProxyConnector.from_url(proxy.key)


def socks_available() -> bool:
    try:
        import aiohttp_socks  # noqa: F401
    except ImportError:
        return False
    return True


async def check_proxy(
    proxy: ProxySpec,
    *,
    test_url: str = DEFAULT_TEST_URL,
    timeout: float = 8.0,
    user_agent: str = "",
) -> tuple[bool, float, str]:
    """Thử đi một request qua proxy. Trả (sống?, giây, lỗi)."""
    started = time.perf_counter()
    headers = {"User-Agent": user_agent or "dnagent-proxy-check/1.0"}
    timeout_obj = aiohttp.ClientTimeout(total=timeout, connect=timeout)
    try:
        if proxy.is_socks:
            connector = socks_connector(proxy)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout_obj) as session:
                async with session.get(test_url, headers=headers) as resp:
                    await resp.read()
                    status = resp.status
        else:
            async with aiohttp.ClientSession(timeout=timeout_obj) as session:
                async with session.get(test_url, headers=headers, **proxy.aiohttp_kwargs()) as resp:
                    await resp.read()
                    status = resp.status
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - proxy chết theo đủ kiểu
        return False, time.perf_counter() - started, exc.__class__.__name__
    latency = time.perf_counter() - started
    if status >= 400:
        return False, latency, f"HTTP {status}"
    return True, latency, ""


# ---------------------------------------------------------------- pool


class ProxyPool:
    """Danh sách proxy sống + xoay vòng theo phiên + tự tải lại."""

    max_proxies = 2000

    def __init__(self, settings: Any):
        self.settings = settings
        self._proxies: dict[str, ProxySpec] = {}
        self._health: dict[str, ProxyHealth] = {}
        self._cursor = 0
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._last_refresh = 0.0
        self._last_error = ""
        self.sources: dict[str, str] = {}
        self.dropped_socks = 0
        self.log: Callable[[str, str], None] | None = None

    # ---------- trạng thái ----------
    @property
    def mode(self) -> str:
        return self.settings.proxy_mode

    @property
    def enabled(self) -> bool:
        return self.mode in ("static", "auto")

    @property
    def is_auto(self) -> bool:
        return self.mode == "auto" and bool(self.settings.proxy_lists)

    def _emit(self, level: str, message: str) -> None:
        if self.log:
            try:
                self.log(level, message)
            except Exception:  # noqa: BLE001 - log hỏng không được làm chết pool
                pass

    def alive(self) -> list[ProxySpec]:
        now = time.time()
        return [p for p in self._proxies.values() if self._health.get(p.key, ProxyHealth()).usable(now)]

    def snapshot(self) -> list[tuple[ProxySpec, ProxyHealth]]:
        """Toàn bộ proxy kèm sức khoẻ, để CLI/server hiển thị."""
        return [(spec, self._health.get(spec.key, ProxyHealth())) for spec in self._proxies.values()]

    def status(self) -> dict[str, Any]:
        alive = self.alive()
        return {
            "mode": self.mode,
            "strategy": self.settings.proxy_strategy,
            "enabled": self.enabled,
            "total": len(self._proxies),
            "alive": len(alive),
            "dead": sum(1 for h in self._health.values() if h.dead),
            "last_refresh": round(self._last_refresh, 1),
            "refresh_interval": self.settings.proxy_refresh,
            "validate": self.settings.proxy_validate,
            "sources": dict(self.sources),
            "last_error": self._last_error,
            "fallback_direct": self.settings.proxy_fallback_direct,
            "socks_support": socks_available(),
            "dropped_socks": self.dropped_socks,
        }

    # ---------- nạp ----------
    def add(self, specs: Iterable[ProxySpec]) -> int:
        added = 0
        for spec in specs:
            if spec.key in self._proxies:
                continue
            if len(self._proxies) >= self.max_proxies:
                break
            self._proxies[spec.key] = spec
            self._health.setdefault(spec.key, ProxyHealth())
            added += 1
        return added

    def _inline_specs(self) -> list[ProxySpec]:
        out: list[ProxySpec] = []
        for raw in self.settings.proxies or []:
            spec = parse_proxy(str(raw), source="config", default_scheme=self.settings.proxy_scheme)
            if spec:
                out.append(spec)
        return out

    async def _fetch(self, source: str, session: aiohttp.ClientSession) -> list[ProxySpec]:
        if source.startswith("file://"):
            path = Path(source[7:])
            return parse_proxy_payload(path.read_text(encoding="utf-8", errors="replace"), source=source)

        if "://" not in source:
            path = Path(source).expanduser()
            if not path.is_file():
                raise FileNotFoundError(str(path))
            return parse_proxy_payload(
                path.read_text(encoding="utf-8", errors="replace"), source=source
            )

        async with session.get(source) as resp:
            body = await resp.text(errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
            return parse_proxy_payload(
                body,
                source=source,
                default_scheme=self.settings.proxy_scheme,
            )

    async def refresh(self, *, force: bool = False, validate: bool | None = None) -> int:
        """Tải lại danh sách từ mọi nguồn rồi kiểm tra sống. Trả số proxy dùng được."""
        if not self.enabled:
            return 0

        async with self._lock:
            now = time.time()
            fresh = len(self._proxies) and (now - self._last_refresh) < self.settings.proxy_refresh
            if fresh and not force:
                return len(self.alive())

            candidates: dict[str, ProxySpec] = {}
            for spec in self._inline_specs():
                candidates[spec.key] = spec

            if self.settings.proxy_lists:
                timeout = aiohttp.ClientTimeout(total=max(10.0, self.settings.proxy_timeout * 3))
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    results = await asyncio.gather(
                        *(self._fetch(src, session) for src in self.settings.proxy_lists),
                        return_exceptions=True,
                    )
                for src, result in zip(self.settings.proxy_lists, results):
                    if isinstance(result, BaseException):
                        self.sources[src] = f"lỗi: {result.__class__.__name__}: {str(result)[:80]}"
                        self._emit("warn", f"Nguồn proxy lỗi ({src}): {str(result)[:80]}")
                        continue
                    self.sources[src] = f"{len(result)} proxy"
                    for spec in result:
                        candidates.setdefault(spec.key, spec)

            socks_ok = socks_available()
            dropped_socks = 0
            specs = []
            for spec in candidates.values():
                if spec.is_socks and not socks_ok:
                    dropped_socks += 1
                    continue
                specs.append(spec)
            self.dropped_socks = dropped_socks
            kept_per_source: dict[str, int] = {}
            for spec in specs:
                if spec.source:
                    kept_per_source[spec.source] = kept_per_source.get(spec.source, 0) + 1
            for src in self.settings.proxy_lists:
                if self.sources.get(src, "").startswith("lỗi"):
                    continue
                kept = kept_per_source.get(src, 0)
                raw = len([1 for c in candidates.values() if c.source == src])
                note = f" · bỏ {raw - kept} socks (thiếu aiohttp-socks)" if raw > kept else ""
                self.sources[src] = f"{kept} proxy{note}"
            if dropped_socks:
                self._emit(
                    "warn",
                    f"Bỏ {dropped_socks} proxy socks vì thiếu thư viện aiohttp-socks "
                    "(cài: pip install aiohttp-socks).",
                )

            # giữ health cũ để proxy vừa chết không bị thử lại ngay
            health = {spec.key: self._health.get(spec.key, ProxyHealth()) for spec in specs}

            do_validate = self.settings.proxy_validate if validate is None else validate
            if do_validate and specs:
                specs, health = await self._validate(specs, health)

            # proxy sống nhanh lên đầu, cắt bớt nếu quá nhiều
            specs.sort(key=lambda p: health[p.key].latency or 99.0)
            specs = specs[: self.max_proxies]

            self._proxies = {spec.key: spec for spec in specs}
            self._health = health
            self._last_refresh = time.time()
            self._last_error = ""

            alive = len(self.alive())
            if alive:
                self._emit(
                    "ok",
                    f"Proxy: {alive}/{len(specs)} sống"
                    + (f" · nguồn: {len(self.settings.proxy_lists)}" if self.settings.proxy_lists else ""),
                )
            else:
                self._emit("warn", "Proxy: không có con nào sống" + (" — dùng kết nối trực tiếp" if self.settings.proxy_fallback_direct else ""))
            return alive

    async def _validate(
        self, specs: list[ProxySpec], health: dict[str, ProxyHealth]
    ) -> tuple[list[ProxySpec], dict[str, ProxyHealth]]:
        semaphore = asyncio.Semaphore(max(1, self.settings.proxy_concurrency))

        async def check(spec: ProxySpec) -> tuple[ProxySpec, bool, float, str]:
            async with semaphore:
                ok, latency, error = await check_proxy(
                    spec,
                    test_url=self.settings.proxy_test_url,
                    timeout=self.settings.proxy_timeout,
                    user_agent=self.settings.user_agent,
                )
                return spec, ok, latency, error

        tasks = [asyncio.create_task(check(spec)) for spec in specs]
        done, pending = await asyncio.wait(tasks, timeout=self.settings.proxy_validate_timeout)
        for task in pending:
            task.cancel()
        if pending:
            self._emit(
                "warn",
                f"Hết {int(self.settings.proxy_validate_timeout)}s kiểm tra proxy — "
                f"dùng {len(done)} con đã xong, bỏ {len(pending)} con còn treo.",
            )

        keep: list[ProxySpec] = []
        for task in done:
            if task.cancelled() or task.exception():
                continue
            spec, ok, latency, error = task.result()
            record = health.setdefault(spec.key, ProxyHealth())
            if ok:
                record.ok += 1
                record.latency = round(latency, 3)
                record.dead = False
                record.cooldown_until = 0.0
                record.last_error = ""
                keep.append(spec)
            else:
                record.fail += 1
                record.dead = True
                record.last_error = error or "không kết nối được"
        return keep, health

    # ---------- chọn proxy ----------
    async def next_proxy(
        self, fingerprint: str = "", exclude: set[str] | None = None
    ) -> ProxySpec | None:
        """Chọn một proxy còn sống. None = không có (client tự quyết định đi trực tiếp)."""
        if not self.enabled:
            return None
        exclude = exclude or set()
        usable = [p for p in self.alive() if p.key not in exclude]
        if not usable:
            await self.refresh(force=self.is_auto)
            usable = [p for p in self.alive() if p.key not in exclude]
        if not usable:
            return None

        strategy = self.settings.proxy_strategy
        if strategy == "random":
            return random.choice(usable)
        if strategy == "round-robin":
            self._cursor = (self._cursor + 1) % len(usable)
            return usable[self._cursor]
        # sticky: mỗi phiên bám một proxy cho hội thoại không nhảy IP
        digest = hashlib.sha256((fingerprint or "default").encode("utf-8")).hexdigest()
        return usable[int(digest, 16) % len(usable)]

    def report_ok(self, proxy: ProxySpec, latency: float = 0.0) -> None:
        record = self._health.setdefault(proxy.key, ProxyHealth())
        record.ok += 1
        record.dead = False
        record.cooldown_until = 0.0
        record.last_error = ""
        if latency:
            record.latency = round(latency, 3)

    def report_fail(self, proxy: ProxySpec, error: str = "") -> None:
        record = self._health.setdefault(proxy.key, ProxyHealth())
        record.fail += 1
        record.last_error = (error or "lỗi")[:120]
        if record.fail >= max(1, self.settings.proxy_max_fail):
            record.cooldown_until = time.time() + max(5.0, self.settings.proxy_cooldown)
            if self.is_auto:
                record.dead = True

    # ---------- vòng đời ----------
    async def start(self) -> None:
        if not self.enabled:
            return
        try:
            await self.refresh(force=not self._proxies)
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{exc.__class__.__name__}: {exc}"
            self._emit("warn", f"Không nạp được proxy: {self._last_error[:120]}")
        if self.is_auto and self.settings.proxy_refresh > 0 and self._task is None:
            self._task = asyncio.create_task(self._refresh_loop())

    async def _refresh_loop(self) -> None:
        interval = max(30.0, self.settings.proxy_refresh)
        while True:
            try:
                await asyncio.sleep(interval)
                await self.refresh(force=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._emit("warn", f"Làm mới proxy lỗi: {exc.__class__.__name__}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
