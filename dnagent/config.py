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
DEFAULT_MODEL = "dn-agent-pro"

# Model thật của dn-agent (lấy từ bundle của trang).
KNOWN_MODELS = ("dn-agent-flash", "dn-agent-pro", "dn-agent-max", "dn-agent-coder")

# Alias quen thuộc -> model dn-agent, để client OpenAI cũ chạy được ngay.
MODEL_ALIASES = {
    "gpt-4o": "dn-agent-pro",
    "gpt-4o-mini": "dn-agent-flash",
    "gpt-4.1": "dn-agent-pro",
    "gpt-4": "dn-agent-pro",
    "gpt-4-turbo": "dn-agent-pro",
    "gpt-3.5-turbo": "dn-agent-flash",
    "o1": "dn-agent-max",
    "o3": "dn-agent-max",
    "o4-mini": "dn-agent-flash",
    "claude-3-5-sonnet": "dn-agent-pro",
    "claude-sonnet-4": "dn-agent-pro",
}

FALLBACK_MODEL_INFO = [
    {
        "id": "dn-agent-flash",
        "object": "model",
        "created": 1700000000,
        "owned_by": "dn-agent",
        "name": "DN-AGENT Flash",
        "description": "Nhanh, nhẹ, phù hợp chat ngắn và việc đơn giản.",
    },
    {
        "id": "dn-agent-pro",
        "object": "model",
        "created": 1700000000,
        "owned_by": "dn-agent",
        "name": "DN-AGENT Pro",
        "description": "Cân bằng tốc độ và chất lượng, dùng mặc định.",
    },
    {
        "id": "dn-agent-max",
        "object": "model",
        "created": 1700000000,
        "owned_by": "dn-agent",
        "name": "DN-AGENT Max",
        "description": "Suy luận sâu nhất, chậm hơn nhưng kỹ hơn.",
    },
    {
        "id": "dn-agent-coder",
        "object": "model",
        "created": 1700000000,
        "owned_by": "dn-agent",
        "name": "DN-AGENT Coder",
        "description": "Tối ưu cho lập trình.",
    },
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
    # both: chấp nhận api_key tĩnh VÀ giá trị cookie dn_session
    # cookie: chỉ chấp nhận cookie dn_session   static: chỉ api_key   none: không kiểm tra
    key_mode: str = "both"
    default_model: str = DEFAULT_MODEL
    tunnel: str = "none"
    ngrok_authtoken: str = ""
    stateless: bool = False
    timeout: float = 300.0
    log_requests: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)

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
        if self.api_key and self.key_mode in ("both", "static"):
            return self.api_key[:6] + "…" + self.api_key[-4:]
        if self.key_mode in ("both", "cookie") and self.cookies.get("dn_session"):
            return "= giá trị cookie dn_session"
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
            "tunnel": os.environ.get("DN_TUNNEL"),
            "ngrok_authtoken": os.environ.get("NGROK_AUTHTOKEN"),
            "timeout": _to_float(os.environ.get("DN_TIMEOUT")),
        }
        for key, value in env_map.items():
            if value not in (None, ""):
                data[key] = value

        if (raw_state := os.environ.get("DN_STATELESS")) is not None:
            data["stateless"] = raw_state.strip().lower() in ("1", "true", "yes", "on")

        valid = {f for f in cls.__dataclass_fields__}
        settings = cls(**{k: v for k, v in data.items() if k in valid})

        if settings.tunnel.lower().strip() in ("cloudflare", "cloudflared", "cf", "try"):
            settings.tunnel = "cloudflare"
        elif settings.tunnel.lower().strip() == "ngrok":
            settings.tunnel = "ngrok"
        else:
            settings.tunnel = "none"

        mode = str(settings.key_mode or "both").strip().lower()
        settings.key_mode = mode if mode in ("both", "cookie", "static", "none") else "both"
        settings.base_url = settings.base_url.rstrip("/")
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


def resolve_model(requested: str | None, default: str) -> str:
    name = (requested or "").strip()
    if not name:
        return default
    return MODEL_ALIASES.get(name.lower(), name)


def accepted_keys(settings: "Settings", cookies: dict[str, str] | None = None) -> list[str]:
    """Danh sách chuỗi được chấp nhận làm API key.

    Mặc định (key_mode=both) nhận cả api_key tĩnh lẫn cookie dn_session,
    nhờ vậy client có thể dùng thẳng cookie làm khoá mà không cần cấu hình thêm.
    """
    mode = settings.key_mode
    if mode == "none":
        return []

    keys: list[str] = []
    if settings.api_key and mode in ("both", "static"):
        keys.append(settings.api_key.strip())

    if mode in ("both", "cookie"):
        jar = cookies if cookies is not None else settings.cookies
        session = (jar.get("dn_session") or "").strip()
        if session:
            keys.append(session)
            keys.append(f"dn_session={session}")
            if len(jar) > 1:
                keys.append("; ".join(f"{k}={v}" for k, v in jar.items()))
    return [k for k in keys if k]


def api_key_hint(settings: "Settings") -> str:
    """Chuỗi ngắn để in ra cho người dùng biết phải gửi gì."""
    if settings.key_mode == "none":
        return "(không kiểm tra)"
    if settings.api_key and settings.key_mode in ("both", "static"):
        return settings.masked_key()
    if settings.key_mode in ("both", "cookie"):
        return "cookie dn_session"
    return "(chưa có khoá)"
