"""Giao diện terminal: banner, bảng trạng thái, dashboard sống."""

from __future__ import annotations

import time
from typing import Any

from rich.align import Align
from rich.console import Console, Group, RenderableType
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .config import FALLBACK_MODEL_INFO, Settings
from .stats import Stats, human_duration, human_int

ACCENT = "bright_cyan"
ACCENT2 = "medium_spring_green"
WARN = "orange1"
BAD = "red3"

LEVEL_STYLE = {
    "info": "grey70",
    "ok": ACCENT2,
    "warn": WARN,
    "error": BAD,
    "req": "cyan",
    "up": ACCENT,
}

BANNER = r"""
 ____  _   _      _                    _
|  _ \| \ | |    / \   __ _  ___ _ __ | |_
| | | |  \| |   / _ \ / _` |/ _ \ '_ \| __|
| |_| | |\  |  / ___ \ (_| |  __/ | | | |_
|____/|_| \_| /_/   \_\__, |\___|_| |_|\__|
                      |___/
"""


def banner_text() -> Text:
    text = Text()
    lines = BANNER.strip("\n").splitlines()
    colors = ["bright_cyan", "cyan", "deep_sky_blue1", "dodger_blue1", "blue1", "medium_spring_green"]
    for i, line in enumerate(lines):
        text.append(line + "\n", style=f"bold {colors[min(i, len(colors) - 1)]}")
    text.append("            O P E N A I   ·   B R I D G E", style="bold white")
    return text


def console() -> Console:
    return Console(highlight=False, soft_wrap=False)


def print_banner(con: Console, settings: Settings) -> None:
    con.print()
    con.print(Align.center(banner_text()))
    con.print(
        Align.center(
            Text("dn-agent  →  OpenAI API  ·  Python 3.15", style="dim")
        )
    )
    con.print()


def masked(value: str) -> str:
    if not value:
        return "(chưa có)"
    return value


def render_settings_panel(settings: Settings) -> Panel:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="grey58", no_wrap=True)
    table.add_column(style="white")
    table.add_row("Upstream", settings.base_url)
    table.add_row("Model mặc định", settings.default_model)
    passthrough = settings.key_mode in ("passthrough", "both")
    table.add_row(
        "Cookie dn_session",
        "(không lưu — lấy từ API key client)" if passthrough else settings.masked_cookie(),
    )
    has_csrf = bool(settings.csrf or settings.cookies.get("dn_csrf"))
    table.add_row(
        "Cookie dn_csrf",
        Text("có", style="green3") if has_csrf else Text("không có", style=WARN),
    )
    table.add_row("Listen", f"http://{settings.host}:{settings.port}")
    table.add_row("API key", settings.masked_key())
    table.add_row("User-Agent", settings.user_agent)
    table.add_row(
        "Turnstile",
        f"{settings.turnstile_mode} · {settings.turnstile_solver_url}"
        if settings.turnstile_mode != "off"
        else "off",
    )
    table.add_row("Tunnel", settings.tunnel)
    if settings.proxy_mode == "off":
        proxy_text = "off (đi trực tiếp)"
    elif settings.proxy_mode == "static":
        proxy_text = f"static · {len(settings.proxies)} proxy"
    else:
        proxy_text = f"auto · {len(settings.proxy_lists)} nguồn · {settings.proxy_strategy}"
    table.add_row("Proxy", proxy_text)
    return Panel(table, title="[bold cyan]CẤU HÌNH[/]", border_style="grey35", padding=(0, 1))


def render_base_url_panel(settings: Settings, api_key: str) -> Panel:
    base = f"http://{settings.host}:{settings.port}/v1"
    table = Table.grid(padding=(0, 2))
    table.add_column(style="grey58", no_wrap=True)
    table.add_column(style="bold white")
    table.add_row("Base URL", base)
    table.add_row("API key", api_key or "(không đặt)")
    if "cookie" in (api_key or ""):
        table.add_row("Gửi kèm", "Authorization: Bearer <giá trị dn_session>")
    table.add_row("Chat", "POST /v1/chat/completions")
    table.add_row("Models", "GET /v1/models")
    table.add_row(
        "Model",
        f"{len(FALLBACK_MODEL_INFO)} model: flash, pro/max × low/medium/high/maximum",
    )
    return Panel(table, title="[bold medium_spring_green]DÙNG VỚI CLIENT OPENAI[/]", border_style="grey35", padding=(0, 1))


def render_quickstart(settings: Settings, api_key: str) -> Panel:
    base = f"http://{settings.host}:{settings.port}/v1"
    key = api_key or "sk-local"
    if "cookie" in key:
        key = "<dn_session>"
    body = Text()
    body.append("curl\n", style="grey58")
    body.append(f"curl {base}/chat/completions \\\n", style="white")
    body.append(f'  -H "Authorization: Bearer {key}" \\\n', style="white")
    body.append('  -H "Content-Type: application/json" \\\n', style="white")
    body.append(
        f"""  -d '{{"model":"{settings.default_model}","messages":[{{"role":"user","content":"Xin chào"}}]}}'\n""",
        style="white",
    )
    body.append("\nPython (openai sdk)\n", style="grey58")
    body.append(f'client = OpenAI(base_url="{base}", api_key="{key}")', style="white")
    return Panel(
        body,
        title="[bold cyan]THỬ NHANH[/]",
        border_style="grey35",
        padding=(0, 1),
    )


def print_startup(con: Console, settings: Settings, api_key: str) -> None:
    print_banner(con, settings)
    con.print(render_settings_panel(settings))
    con.print(render_base_url_panel(settings, api_key))
    if settings.tunnel != "none":
        con.print(
            Panel(
                Text(
                    "Đang mở tunnel… địa chỉ công khai sẽ hiện ở dashboard bên dưới.",
                    style="grey70",
                ),
                border_style="grey35",
                padding=(0, 1),
            )
        )
    con.print(render_quickstart(settings, api_key))


class Dashboard:
    """Bảng sống: trạng thái, số liệu, log gần đây."""

    def __init__(self, stats: Stats, settings: Settings, api_key: str, con: Console):
        self.stats = stats
        self.settings = settings
        self.api_key = api_key
        self.con = con
        self.live: Live | None = None
        self._plain = not con.is_terminal

    # ---------- log ----------
    def log(self, level: str, message: str) -> None:
        self.stats.log(level, message)
        if self._plain:
            stamp = time.strftime("%H:%M:%S")
            self.con.print(f"[grey50]{stamp}[/] [{LEVEL_STYLE.get(level, 'white')}]{message}[/]")

    def set_tunnel(self, provider: str, url: str) -> None:
        self.stats.tunnel_provider = provider
        self.stats.tunnel_url = url

    # ---------- render ----------
    def _header(self) -> RenderableType:
        title = Text(" DN-AGENT · OPENAI BRIDGE ", style="bold black on bright_cyan")
        right = Text(f" uptime {human_duration(self.stats.uptime)} ", style="grey70")
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")
        grid.add_column(justify="right")
        grid.add_row(title, right)
        return Panel(grid, border_style=ACCENT, padding=(0, 1))

    def _stats(self) -> RenderableType:
        s = self.stats
        table = Table.grid(expand=True, padding=(0, 2))
        for _ in range(6):
            table.add_column(justify="center")
        cells = [
            ("REQUESTS", human_int(s.requests), "white"),
            ("STREAM", human_int(s.streams), ACCENT),
            ("ERRORS", human_int(s.errors), BAD if s.errors else "grey58"),
            ("TOKENS IN", human_int(s.prompt_tokens), "grey70"),
            ("TOKENS OUT", human_int(s.completion_tokens), ACCENT2),
            ("MODEL", s.last_model or "—", "grey70"),
        ]
        for label, value, color in cells:
            table.add_row(
                Text(label, style="grey50"),
                Text(str(value), style=f"bold {color}"),
            )
        return Panel(table, border_style="grey35", padding=(0, 1))

    def _tunnel(self) -> RenderableType:
        s = self.stats
        if s.tunnel_url:
            body = Text()
            body.append("PUBLIC  ", style="grey50")
            body.append(f"{s.tunnel_url}/v1", style=f"bold {ACCENT2}")
            body.append(f"\n{s.tunnel_provider}", style="grey50")
            style = ACCENT2
        else:
            body = Text("Tunnel chưa bật — server chỉ nghe trong máy.", style="grey58")
            style = "grey35"
        return Panel(body, title="[grey58]TUNNEL[/]", border_style=style, padding=(0, 1))

    def _logs(self) -> RenderableType:
        table = Table(expand=True, show_edge=False, pad_edge=False, box=None)
        table.add_column("time", style="grey42", width=8, no_wrap=True)
        table.add_column("event", ratio=1)
        entries = list(self.stats.logs)[-12:]
        if not entries:
            table.add_row("", Text("chưa có hoạt động", style="grey42"))
        for entry in entries:
            stamp = time.strftime("%H:%M:%S", time.localtime(entry.at))
            table.add_row(stamp, Text(entry.message, style=LEVEL_STYLE.get(entry.level, "white")))
        return Panel(table, title="[grey58]HOẠT ĐỘNG[/]", border_style="grey35", padding=(0, 1))

    def render(self) -> RenderableType:
        layout = Layout()
        layout.split_column(
            Layout(self._header(), size=3),
            Layout(self._stats(), size=4),
            Layout(self._tunnel(), size=4),
            Layout(self._logs(), ratio=1),
        )
        return layout

    # ---------- vòng đời ----------
    def __enter__(self) -> "Dashboard":
        if not self._plain:
            self.live = Live(
                self.render(),
                console=self.con,
                refresh_per_second=4,
                screen=False,
                transient=False,
            )
            self.live.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        if self.live:
            self.live.__exit__(*exc)


def print_ok(con: Console, message: str) -> None:
    con.print(f"[bold {ACCENT2}]✓[/] {message}")


def print_err(con: Console, message: str) -> None:
    con.print(f"[bold {BAD}]✗[/] {message}")


def print_warn(con: Console, message: str) -> None:
    con.print(f"[bold {WARN}]![/] {message}")


def kv_panel(title: str, rows: dict[str, Any], border: str = "grey35") -> Panel:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="grey58", no_wrap=True)
    table.add_column(style="white")
    for key, value in rows.items():
        table.add_row(str(key), str(value))
    return Panel(table, title=f"[bold cyan]{title}[/]", border_style=border, padding=(0, 1))
