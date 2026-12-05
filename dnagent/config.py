"""Cấu hình: file JSON + biến môi trường + tham số dòng lệnh."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

APP_DIR = Path(os.environ.get("DN_APP_DIR") or (Path.home() / ".config" / "dnagent"))
CONFIG_PATH = APP_DIR / "config.json"
BIN_DIR = APP_DIR / "bin"

DEFAULT_BASE_URL = "https://dn-agent.vercel.app"
DEFAULT_PROXY_TEST_URL = "https://api.ipify.org?format=json"
DEFAULT_MODEL = "dn-agent-pro-medium"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

# ------------------------------------------------------------------ model
# dn-agent nhận "model" (flash/pro/max/coder) + "reasoning" (low/medium/high/maximum).
REASONING_LEVELS = ("low", "medium", "high", "maximum")


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    upstream: str
    reasoning: str | None = None
    description: str = ""


def _level_label(level: str) -> str:
    return level.capitalize() if level != "maximum" else "Maximum"


MODEL_CATALOG: list[ModelSpec] = [
    ModelSpec(
        "dn-agent-flash",
        "DN-AGENT Flash",
        "dn-agent-flash",
        None,
        "Nhanh, nhẹ, phù hợp chat ngắn và việc đơn giản.",
    )
]
for _level in REASONING_LEVELS:
    MODEL_CATALOG.append(
        ModelSpec(
            f"dn-agent-pro-{_level}",
            f"DN-AGENT Pro {_level}",
            "dn-agent-pro",
            _level,
            f"DN-AGENT Pro, mức suy luận {_level}.",
        )
    )
for _level in REASONING_LEVELS:
    MODEL_CATALOG.append(
        ModelSpec(
            f"dn-agent-max-{_level}",
            f"DN-AGENT Max {_level}",
            "dn-agent-max",
            _level,
            f"DN-AGENT Max, mức suy luận {_level}.",
        )
    )

# Vẫn nhận các id cũ / id gốc, nhưng không quảng cáo trong /v1/models.
_EXTRA_SPECS = [
    ModelSpec("dn-agent-pro", "DN-AGENT Pro", "dn-agent-pro", None, "DN-AGENT Pro mặc định."),
    ModelSpec("dn-agent-max", "DN-AGENT Max", "dn-agent-max", None, "DN-AGENT Max mặc định."),
    ModelSpec("dn-agent-coder", "DN-AGENT Coder", "dn-agent-coder", None, "Tối ưu cho lập trình."),
]

KNOWN_MODELS = tuple(spec.id for spec in MODEL_CATALOG)

MODEL_ALIASES = {
    "gpt-4o": "dn-agent-pro-medium",
    "gpt-4o-mini": "dn-agent-flash",
    "gpt-4.1": "dn-agent-pro-medium",
    "gpt-4": "dn-agent-pro",
    "gpt-4-turbo": "dn-agent-pro",
    "gpt-3.5-turbo": "dn-agent-flash",
    "o1": "dn-agent-max-high",
    "o3": "dn-agent-max-maximum",
    "o4-mini": "dn-agent-flash",
    "claude-3-5-sonnet": "dn-agent-pro-medium",
    "claude-sonnet-4": "dn-agent-pro-medium",
    # viết tắt
    "pro": "dn-agent-pro",
    "max": "dn-agent-max",
    "flash": "dn-agent-flash",
    # tên gọi khác của maximum
    "dn-agent-pro-max": "dn-agent-pro-maximum",
    "dn-agent-max-max": "dn-agent-max-maximum",
    "dn-agent-pro-hi": "dn-agent-pro-high",
    "dn-agent-max-hi": "dn-agent-max-high",
}

_ALL_SPECS = {spec.id: spec for spec in [*MODEL_CATALOG, *_EXTRA_SPECS]}

FALLBACK_MODEL_INFO = [
    {
        "id": spec.id,
        "object": "model",
        "created": 1700000000,
        "owned_by": "dn-agent",
        "name": spec.label,
        "description": spec.description,
        "reasoning": spec.reasoning,
        "upstream_model": spec.upstream,
    }
    for spec in MODEL_CATALOG
]

_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


@dataclass
class Settings:
    base_url: str = DEFAULT_BASE_URL
    cookie: str = ""
    csrf: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    api_key: str = ""
    # passthrough: API key client gửi chính là cookie (không lưu sẵn)
    # static: chỉ nhận api_key cố định, cookie lấy từ cấu hình
    # both: api_key cố định -> cookie cấu hình; token khác -> coi là cookie
    # none: không kiểm tra, dùng cookie cấu hình
    key_mode: str = "passthrough"
    default_model: str = DEFAULT_MODEL
    user_agent: str = DEFAULT_USER_AGENT
    # Turnstile / Cloudflare challenge
    turnstile_mode: str = "challenge"  # off | challenge | always
    turnstile_solver_url: str = "http://127.0.0.1:5000"
    turnstile_sitekey: str = ""
    turnstile_url: str = ""
    turnstile_timeout: float = 90.0
    tunnel: str = "none"
    ngrok_authtoken: str = ""
    stateless: bool = False
    timeout: float = 300.0
    log_requests: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)

    # ---------- proxy ----------
    # off: đi trực tiếp · static: chỉ dùng proxy khai báo tay
    # auto: tải danh sách từ proxy_lists rồi lọc con sống
    proxy_mode: str = "off"
    proxies: list[str] = field(default_factory=list)
    proxy_lists: list[str] = field(default_factory=list)
    proxy_scheme: str = "http"  # scheme mặc định cho dòng không ghi scheme
    proxy_strategy: str = "sticky"  # sticky | round-robin | random
    proxy_validate: bool = True
    proxy_test_url: str = DEFAULT_PROXY_TEST_URL
    proxy_timeout: float = 8.0
    proxy_concurrency: int = 40
    proxy_validate_timeout: float = 60.0  # giây, kiểm tra xong con nào dùng con đó
    proxy_refresh: float = 600.0  # giây, 0 = không tự làm mới
    proxy_tries: int = 3  # số proxy thử cho một request
    proxy_max_fail: int = 3
    proxy_cooldown: float = 120.0
    proxy_fallback_direct: bool = True  # hết proxy sống thì đi trực tiếp

    # ---------- tiện ích ----------
    @property
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/api/chat"

    @property
    def cookies(self) -> dict[str, str]:
        return parse_cookies(self.cookie)

    def masked_cookie(self) -> str:
        value = self.cookies.get("dn_session", "")
        if not value:
            return "(chưa có)"
        if len(value) <= 12:
            return value[:2] + "…" + value[-2:]
        return f"{value[:6]}…{value[-4:]} ({len(value)} ký tự)"

    def masked_key(self) -> str:
        if self.key_mode == "none":
            return "(không kiểm tra — ai vào được cổng cũng gọi được)"
        if self.key_mode == "passthrough":
            return "= cookie dn_session client gửi lên"
        if self.api_key:
            return self.api_key[:6] + "…" + self.api_key[-4:]
        if self.cookies.get("dn_session"):
            return "= cookie dn_session trong cấu hình"
        return "(chưa có khoá)"

    def to_saved(self) -> dict[str, Any]:
        data = asdict(self)
        # Không lưu mấy thứ chỉ có ý nghĩa tạm thời.
        data.pop("extra_headers", None)
        return data

    # ---------- nạp / lưu ----------
    @classmethod
    def load(cls) -> "Settings":
        load_dotenv_files()
        data: dict[str, Any] = {}

        if CONFIG_PATH.exists():
            try:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data.update({k: v for k, v in raw.items() if v is not None})
            except (OSError, ValueError):
                pass

        env_map = {
            "base_url": os.environ.get("DN_BASE_URL"),
            "cookie": os.environ.get("DN_SESSION_COOKIE") or os.environ.get("DN_COOKIE"),
            "csrf": os.environ.get("DN_CSRF"),
            "host": os.environ.get("DN_HOST"),
            "port": _to_int(os.environ.get("DN_PORT")),
            "api_key": os.environ.get("DN_API_KEY"),
            "key_mode": os.environ.get("DN_KEY_MODE"),
            "default_model": os.environ.get("DN_DEFAULT_MODEL"),
            "user_agent": os.environ.get("DN_USER_AGENT"),
            "turnstile_mode": os.environ.get("DN_TURNSTILE_MODE"),
            "turnstile_solver_url": os.environ.get("DN_TURNSTILE_SOLVER"),
            "turnstile_sitekey": os.environ.get("DN_TURNSTILE_SITEKEY"),
            "turnstile_url": os.environ.get("DN_TURNSTILE_URL"),
            "turnstile_timeout": _to_float(os.environ.get("DN_TURNSTILE_TIMEOUT")),
            "tunnel": os.environ.get("DN_TUNNEL"),
            "ngrok_authtoken": os.environ.get("NGROK_AUTHTOKEN"),
            "timeout": _to_float(os.environ.get("DN_TIMEOUT")),
            "proxy_mode": os.environ.get("DN_PROXY_MODE"),
            "proxy_scheme": os.environ.get("DN_PROXY_SCHEME"),
            "proxy_strategy": os.environ.get("DN_PROXY_STRATEGY"),
            "proxy_test_url": os.environ.get("DN_PROXY_TEST_URL"),
            "proxy_timeout": _to_float(os.environ.get("DN_PROXY_TIMEOUT")),
            "proxy_concurrency": _to_int(os.environ.get("DN_PROXY_CONCURRENCY")),
            "proxy_validate_timeout": _to_float(os.environ.get("DN_PROXY_VALIDATE_TIMEOUT")),
            "proxy_refresh": _to_float(os.environ.get("DN_PROXY_REFRESH")),
            "proxy_tries": _to_int(os.environ.get("DN_PROXY_TRIES")),
        }
        for key, value in env_map.items():
            if value not in (None, ""):
                data[key] = value

        if (raw_state := os.environ.get("DN_STATELESS")) is not None:
            data["stateless"] = raw_state.strip().lower() in ("1", "true", "yes", "on")

        if (raw_proxies := os.environ.get("DN_PROXY")) is not None:
            data["proxies"] = _split_list(raw_proxies)
        if (raw_lists := os.environ.get("DN_PROXY_LIST") or os.environ.get("DN_PROXY_LISTS")) is not None:
            data["proxy_lists"] = _split_list(raw_lists)
        if (raw_validate := os.environ.get("DN_PROXY_VALIDATE")) is not None:
            data["proxy_validate"] = raw_validate.strip().lower() in ("1", "true", "yes", "on")
        if (raw_fallback := os.environ.get("DN_PROXY_FALLBACK")) is not None:
            data["proxy_fallback_direct"] = raw_fallback.strip().lower() in ("1", "true", "yes", "on")

        valid = {f for f in cls.__dataclass_fields__}
        settings = cls(**{k: v for k, v in data.items() if k in valid})

        if settings.tunnel.lower().strip() in ("cloudflare", "cloudflared", "cf", "try"):
            settings.tunnel = "cloudflare"
        elif settings.tunnel.lower().strip() == "ngrok":
            settings.tunnel = "ngrok"
        else:
            settings.tunnel = "none"

        mode = str(settings.key_mode or "passthrough").strip().lower()
        if mode == "cookie":
            mode = "passthrough"
        settings.key_mode = mode if mode in ("passthrough", "static", "both", "none") else "passthrough"

        tmode = str(settings.turnstile_mode or "challenge").strip().lower()
        settings.turnstile_mode = tmode if tmode in ("off", "challenge", "always") else "challenge"

        settings.user_agent = (settings.user_agent or DEFAULT_USER_AGENT).strip()
        settings.base_url = settings.base_url.rstrip("/")
        settings.proxies = _split_list(settings.proxies)
        settings.proxy_lists = _split_list(settings.proxy_lists)
        settings.proxy_scheme = _proxy_scheme(settings.proxy_scheme)

        # Chưa khai báo mode: suy ra từ dữ liệu đang có (config tay chỉ thêm proxy cũng chạy).
        pmode = str(data.get("proxy_mode") or "").strip().lower()
        if not pmode:
            pmode = "auto" if settings.proxy_lists else ("static" if settings.proxies else "off")
        settings.proxy_mode = pmode if pmode in ("off", "static", "auto") else "off"
        if settings.proxy_mode == "auto" and not settings.proxy_lists:
            settings.proxy_mode = "static" if settings.proxies else "off"
        if settings.proxy_mode == "static" and not settings.proxies:
            settings.proxy_mode = "auto" if settings.proxy_lists else "off"

        strategy = str(settings.proxy_strategy or "sticky").strip().lower()
        settings.proxy_strategy = strategy if strategy in ("sticky", "round-robin", "random") else "sticky"
        settings.proxy_tries = max(1, min(10, int(settings.proxy_tries or 3)))
        settings.proxy_concurrency = max(1, min(500, int(settings.proxy_concurrency or 40)))
        settings.proxy_validate_timeout = max(5.0, float(settings.proxy_validate_timeout or 60.0))
        settings.proxy_timeout = max(1.0, float(settings.proxy_timeout or 8.0))
        settings.proxy_refresh = max(0.0, float(settings.proxy_refresh if settings.proxy_refresh is not None else 600.0))
        settings.proxy_test_url = (settings.proxy_test_url or DEFAULT_PROXY_TEST_URL).strip()
        return settings

    def save(self) -> None:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(self.to_saved(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        try:
            os.chmod(CONFIG_PATH, stat.S_IRUSR | stat.S_IWUSR)  # 0600: cookie là bí mật
        except OSError:
            pass


def _split_list(value: Any) -> list[str]:
    """Nhận list sẵn hoặc chuỗi 'a,b\\nc' -> list sạch."""
    if value is None:
        return []
    if isinstance(value, str):
        items: list[Any] = re.split(r"[,\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _proxy_scheme(value: str | None) -> str:
    scheme = str(value or "http").strip().lower().rstrip(":")
    aliases = {"socks": "socks5", "socks5h": "socks5", "socks4a": "socks4"}
    scheme = aliases.get(scheme, scheme)
    return scheme if scheme in ("http", "https", "socks4", "socks5") else "http"


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _to_float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def load_dotenv_files() -> None:
    """Nạp .env cạnh project (nếu có). Không ghi đè biến môi trường đã có."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for path in (Path.cwd() / ".env", APP_DIR / ".env"):
        if path.is_file():
            load_dotenv(path, override=False)


def parse_cookies(blob: str) -> dict[str, str]:
    """Nhận 'dn_session=abc; dn_csrf=xyz', 'abc' hoặc cả chuỗi cookie dán từ browser."""
    blob = (blob or "").strip()
    if not blob:
        return {}
    if "=" not in blob:
        return {"dn_session": blob}

    cookies: dict[str, str] = {}
    for part in blob.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if name and _COOKIE_NAME_RE.match(name):
            cookies[name] = value
    if not cookies:
        return {"dn_session": blob}
    return cookies


def normalize_model(name: str) -> str:
    """'DN-AGENT Pro Low' / 'dn_agent_pro_low' -> 'dn-agent-pro-low'."""
    value = (name or "").strip().lower().replace("_", "-")
    value = re.sub(r"\s+", "-", value)
    value = re.sub(r"-{2,}", "-", value)
    return value.strip("-")


def resolve_model(requested: str | None, default: str) -> str:
    raw = (requested or "").strip()
    if not raw:
        return default
    name = normalize_model(raw)
    name = MODEL_ALIASES.get(name, name)
    if name in _ALL_SPECS:
        return name
    # "pro low" đã thành "pro-low" -> thử ghép tiền tố
    if not name.startswith("dn-agent-"):
        candidate = f"dn-agent-{name}"
        if candidate in _ALL_SPECS:
            return candidate
    return name


def model_spec(model_id: str) -> ModelSpec:
    name = MODEL_ALIASES.get(normalize_model(model_id), normalize_model(model_id))
    spec = _ALL_SPECS.get(name)
    if spec:
        return spec
    # thử tách tier + mức suy luận
    match = re.match(r"^dn-agent-(flash|pro|max|coder)(?:-(low|medium|high|maximum))?$", name)
    if match:
        tier, level = match.group(1), match.group(2)
        if tier == "coder":
            return _ALL_SPECS["dn-agent-coder"]
        return ModelSpec(
            name,
            f"DN-AGENT {tier.capitalize()}{(' ' + _level_label(level)) if level else ''}",
            f"dn-agent-{tier}",
            level,
            "",
        )
    return _ALL_SPECS["dn-agent-pro"]


_COOKIE_PREFIXES = ("dn_session=", "dn_csrf=", "cf_clearance=")


def cookies_from_token(token: str) -> dict[str, str]:
    """Đổi API key client gửi thành cookie để dùng cho upstream.

    Nhận: giá trị dn_session thuần, 'dn_session=...', hoặc cả chuỗi cookie
    'dn_session=...; dn_csrf=...; cf_clearance=...'.

    Giá trị session thuần có thể chứa '=' (padding base64) nên không thể cứ thấy
    '=' là coi là chuỗi cookie — nếu vậy key 'eyJ...==' sẽ bị cắt thành cookie rác
    và request bị 401 oan.
    """
    token = (token or "").strip().strip('"').strip("'")
    if not token:
        return {}
    lowered = token.lower()
    looks_like_cookie_string = ";" in token or lowered.startswith(_COOKIE_PREFIXES)
    if not looks_like_cookie_string:
        return {"dn_session": token}
    return parse_cookies(token)


def api_key_hint(settings: "Settings") -> str:
    """Chuỗi ngắn để in ra cho người dùng biết phải gửi gì."""
    if settings.key_mode == "none":
        return "(không kiểm tra)"
    if settings.key_mode == "passthrough":
        return "cookie dn_session client gửi lên"
    if settings.api_key:
        return settings.masked_key()
    if settings.cookies.get("dn_session"):
        return "cookie dn_session trong cấu hình"
    return "(chưa có khoá)"


def turnstile_enabled(settings: "Settings") -> bool:
    return str(settings.turnstile_mode or "challenge").lower() in ("challenge", "always")
