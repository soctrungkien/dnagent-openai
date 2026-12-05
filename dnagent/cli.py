"""Giao diện dòng lệnh: menu, serve, cookie, chat, models."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
from typing import Any

from aiohttp import web
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import (
    CONFIG_PATH,
    FALLBACK_MODEL_INFO,
    Settings,
    api_key_hint,
    cookies_from_token,
    model_spec,
    parse_cookies,
    resolve_model,
)
from .convert import build_upstream_payload, extract_conversation_id, extract_text
from .server import create_app
from .stats import Stats
from .tunnel import TunnelError, start_tunnel
from .ui import (
    ACCENT,
    ACCENT2,
    WARN,
    Dashboard,
    console,
    kv_panel,
    print_banner,
    print_err,
    print_ok,
    print_startup,
    print_warn,
)
from .upstream import Credentials, DNAgentClient, UpstreamError, probe

MENU = """
[bold cyan]1[/]  ▶  Khởi động server OpenAI-compatible
[bold cyan]2[/]  🔑 Cập nhật cookie dn_session
[bold cyan]3[/]  🩺 Kiểm tra phiên đăng nhập
[bold cyan]4[/]  📋 Xem danh sách model
[bold cyan]5[/]  💬 Chat thử trong terminal
[bold cyan]6[/]  ⚙  Xem cấu hình / tunnel
[bold cyan]7[/]  🧪 Kiểm tra API key (đúng luồng server)
[bold cyan]0[/]  ✕  Thoát
"""


# ---------------------------------------------------------------- tiện ích


def _describe_auth(settings: Settings, con: Console) -> None:
    """In rõ client phải gửi gì làm API key."""
    mode = settings.key_mode

    if mode == "none":
        con.print(
            f"[{WARN}]![/] key-mode=none: không kiểm tra khoá, dùng cookie trong cấu hình."
        )
        return

    if mode == "passthrough":
        con.print(
            Panel(
                Text.from_markup(
                    "API key client gửi lên [bold]chính là cookie dn_session[/].\n"
                    "Server [bold]không lưu cookie nào[/]; mỗi request tự dùng cookie của người gửi.\n"
                    "Client: [bold]Authorization: Bearer <dn_session>[/]"
                ),
                border_style=ACCENT2,
                title=f"[bold {ACCENT2}]XÁC THỰC[/]",
                padding=(0, 1),
            )
        )
        return

    if mode == "both":
        con.print(
            Panel(
                Text.from_markup(
                    "Nhận [bold]Bearer <dn_session>[/] (cookie của client) "
                    "hoặc API key tĩnh nếu đã cấu hình.\n"
                    f"API key tĩnh: [bold]{settings.masked_key()}[/]"
                ),
                border_style=ACCENT2,
                title=f"[bold {ACCENT2}]XÁC THỰC[/]",
                padding=(0, 1),
            )
        )
        return

    # static
    if settings.api_key:
        con.print(
            f"[grey58]API key:[/] [bold]{settings.masked_key()}[/]  "
            "[grey58](cookie lấy từ cấu hình)[/]"
        )
    else:
        con.print(f"[{WARN}]![/] key-mode=static nhưng chưa có --api-key: mọi request sẽ bị từ chối.")


def _needs_stored_cookie(settings: Settings) -> bool:
    if settings.key_mode in ("passthrough", "both"):
        return False
    return True


def _user_summary(info: dict[str, Any]) -> dict[str, str]:
    user = info.get("user") if isinstance(info, dict) else None
    if not isinstance(user, dict):
        return {"Trạng thái": "không có dữ liệu người dùng"}
    rows: dict[str, str] = {}
    for key, label in (
        ("email", "Email"),
        ("name", "Tên"),
        ("displayName", "Tên hiển thị"),
        ("plan", "Gói"),
        ("effectivePlan", "Gói hiệu lực"),
        ("role", "Vai trò"),
        ("id", "User ID"),
    ):
        value = user.get(key)
        if value not in (None, ""):
            rows[label] = str(value)
    if not rows:
        rows["Người dùng"] = json.dumps(user, ensure_ascii=False)[:300]
    return rows


def _save_cookie(settings: Settings, blob: str) -> tuple[bool, str]:
    cookies = parse_cookies(blob)
    if not cookies.get("dn_session"):
        return False, "Không tìm thấy dn_session trong chuỗi vừa dán."
    settings.cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())
    settings.csrf = cookies.get("dn_csrf", settings.csrf)
    settings.save()
    return True, "Đã lưu cookie vào " + str(CONFIG_PATH)


async def _validate(settings: Settings, con: Console) -> bool:
    with con.status("[grey58]Đang kiểm tra phiên dn-agent…[/]", spinner="dots"):
        ok, info = await probe(settings)
    if ok and isinstance(info, dict):
        print_ok(con, "Cookie còn sống.")
        con.print(kv_panel("PHIÊN ĐĂNG NHẬP", _user_summary(info), ACCENT2))
        return True
    reason = info if isinstance(info, str) else "dn-agent trả về authenticated=false."
    print_err(con, f"Cookie không dùng được: {reason}")
    con.print(
        Panel(
            Text.from_markup(
                "Mở dn-agent trên trình duyệt đã đăng nhập → F12 → Application/Storage → Cookies → "
                "chép [bold]dn_session[/] (và [bold]dn_csrf[/] nếu có), rồi chạy:\n"
                f"[bold {ACCENT}]python run.py set-cookie[/]"
            ),
            border_style="grey35",
            title="[grey58]LẤY LẠI COOKIE[/]",
            padding=(0, 1),
        )
    )
    return False


# ---------------------------------------------------------------- lệnh


async def cmd_check(settings: Settings) -> int:
    con = console()
    print_banner(con, settings)
    con.print(kv_panel("CẤU HÌNH", {"Upstream": settings.base_url, "Cookie": settings.masked_cookie()}))
    return 0 if await _validate(settings, con) else 1


async def cmd_set_cookie(settings: Settings, value: str | None) -> int:
    con = console()
    print_banner(con, settings)
    con.print(
        Panel(
            Text.from_markup(
                "Dán cookie từ trình duyệt. Nhận cả hai kiểu:\n"
                f"  • [grey70]dn_session=eyJ…; dn_csrf=abc[/]\n"
                f"  • [grey70]eyJ…[/] (chỉ giá trị dn_session)"
            ),
            border_style="grey35",
            title="[grey58]COOKIE DN-AGENT[/]",
            padding=(0, 1),
        )
    )
    blob = value or Prompt.ask("[bold]Cookie[/]", password=True)
    ok, message = _save_cookie(settings, blob)
    if not ok:
        print_err(con, message)
        return 1
    print_ok(con, message)
    return 0 if await _validate(settings, con) else 1


async def cmd_models(settings: Settings) -> int:
    con = console()
    print_banner(con, settings)

    table = Table(title="MODEL", border_style="grey35", header_style=f"bold {ACCENT}")
    table.add_column("ID", style="bold white", no_wrap=True)
    table.add_column("Tên", style="white", no_wrap=True)
    table.add_column("Suy luận", style="cyan", no_wrap=True)
    table.add_column("Mô tả", style="grey62")
    for item in FALLBACK_MODEL_INFO:
        table.add_row(
            str(item["id"]),
            str(item.get("name", "")),
            str(item.get("reasoning") or "—"),
            str(item.get("description", "")),
        )
    con.print(table)
    con.print(
        "[grey58]Mỗi mức suy luận là một model riêng. Gửi đúng id ở trường 'model'.[/]"
    )
    return 0


async def cmd_chat(settings: Settings, model: str | None, system: str | None) -> int:
    con = console()
    print_banner(con, settings)
    if not settings.cookies.get("dn_session"):
        print_err(con, "Chưa có cookie dn_session. Chạy: python run.py set-cookie")
        return 2
    if not await _validate(settings, con):
        return 1

    requested = resolve_model(model, settings.default_model)
    spec = model_spec(requested)
    chosen = spec.id
    con.print(
        Panel(
            Text.from_markup(
                f"Model: [bold {ACCENT}]{chosen}[/]   ·   "
                "[grey58]/new để mở hội thoại mới · /exit để thoát[/]"
            ),
            border_style="grey35",
            padding=(0, 1),
        )
    )

    client = DNAgentClient(settings)
    await client.start()
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    conversation_id: str | None = None

    try:
        while True:
            try:
                text = Prompt.ask(f"[bold {ACCENT2}]bạn[/]")
            except (EOFError, KeyboardInterrupt):
                break
            text = text.strip()
            if not text:
                continue
            if text in ("/exit", "/quit", "exit", "quit"):
                break
            if text == "/new":
                messages.clear()
                if system:
                    messages.append({"role": "system", "content": system})
                conversation_id = None
                print_ok(con, "Đã mở hội thoại mới.")
                continue

            messages.append({"role": "user", "content": text})
            body = {"model": chosen, "messages": messages}
            payload, _counted = build_upstream_payload(
                body,
                model=spec.upstream,
                conversation_id=conversation_id,
                default_reasoning=spec.reasoning,
            )
            con.print(f"[bold {ACCENT}]bot[/] ", end="")
            parts: list[str] = []
            try:
                async for event in client.chat_stream(payload):
                    etype = str(event.get("type") or event.get("event") or "").lower()
                    if etype == "meta":
                        conversation_id = extract_conversation_id(event) or conversation_id
                    elif etype in ("delta", ""):
                        piece = extract_text(event)
                        if piece:
                            parts.append(piece)
                            con.print(piece, end="", soft_wrap=True)
                    elif etype == "done":
                        conversation_id = extract_conversation_id(event) or conversation_id
                        break
            except UpstreamError as exc:
                con.print()
                print_err(con, exc.message)
                messages.pop()
                continue

            con.print()
            answer = "".join(parts)
            messages.append({"role": "assistant", "content": answer})
            if not answer:
                print_warn(con, "Không nhận được nội dung trả về.")
            con.print()
    finally:
        await client.close()
    return 0


async def cmd_check_api(settings: Settings, key: str | None, model: str | None) -> int:
    """Chạy đúng luồng server dùng cho một API key, in từng bước để biết tắc ở đâu."""
    con = console()
    print_banner(con, settings)

    token = (key or Prompt.ask("[bold]API key (cookie dn_session)[/]", password=True)).strip()
    if not token:
        print_err(con, "Chưa nhập API key.")
        return 2

    requested = resolve_model(model, settings.default_model)
    spec = model_spec(requested)
    creds = Credentials(cookies=cookies_from_token(token))

    table = Table(box=None, pad_edge=False, show_header=False, border_style="grey35")
    table.add_column("", no_wrap=True, width=3)
    table.add_column("Bước", style="bold white", no_wrap=True)
    table.add_column("Kết quả", style="grey70")

    def step(ok: bool, name: str, detail: str = "") -> None:
        table.add_row("✓" if ok else "✗", name, detail)

    client = DNAgentClient(settings)
    await client.start()
    hint = ""
    exit_code = 1
    try:
        if not creds.session:
            step(False, "Đọc API key", "không tìm thấy dn_session trong key")
            hint = "Key phải là giá trị dn_session (hoặc chuỗi cookie dn_session=...; dn_csrf=...)."
        else:
            step(True, "Đọc API key", f"dn_session dài {len(creds.session)} ký tự")

            creds = await client.prepare(creds)
            step(bool(creds.csrf), "CSRF cho phiên", "đã có dn_csrf" if creds.csrf else "không lấy được")

            try:
                info = await client.session_info(creds)
                authed = bool(info.get("authenticated"))
                step(authed, "Cookie còn sống", "authenticated=true" if authed else "authenticated=false")
                if not authed:
                    hint = "Cookie hết hạn hoặc chưa đúng. Lấy lại dn_session từ trình duyệt."
            except UpstreamError as exc:
                step(False, "Kiểm tra phiên", f"{exc.status}: {exc.message[:120]}")
                hint = exc.message

            payload: dict[str, Any] = {
                "content": "ping",
                "model": spec.upstream,
                "savePreference": False,
            }
            if spec.reasoning:
                payload["reasoning"] = spec.reasoning

            parts: list[str] = []
            try:
                async for event in client.chat_stream(payload, creds):
                    etype = str(event.get("type") or event.get("event") or "").lower()
                    if etype in ("delta", ""):
                        piece = extract_text(event)
                        if piece:
                            parts.append(piece)
                    elif etype == "done":
                        break
                answer = "".join(parts)
                step(bool(answer), "Gửi tin nhắn", f"{len(answer)} ký tự trả về" if answer else "không có nội dung")
                if answer:
                    exit_code = 0
                    con.print(
                        Panel(
                            Text(answer[:400], style="white"),
                            title=f"[bold {ACCENT2}]dn-agent trả lời[/]",
                            border_style="grey35",
                            padding=(0, 1),
                        )
                    )
                else:
                    hint = "Kết nối được nhưng không có nội dung trả về. Thử model khác hoặc kiểm tra hạn mức gói."
            except UpstreamError as exc:
                step(False, "Gửi tin nhắn", f"{exc.status}: {exc.message[:160]}")
                hint = exc.message
    finally:
        await client.close()

    con.print(table)
    if hint:
        print_err(con, hint)
    elif exit_code == 0:
        print_ok(con, "API key dùng được: chat qua /v1/chat/completions chạy bình thường.")
    return exit_code


async def run_server(settings: Settings, force: bool = False) -> int:
    con = console()
    stats = Stats()
    _describe_auth(settings, con)
    print_startup(con, settings, api_key_hint(settings))

    if _needs_stored_cookie(settings):
        if not settings.cookies.get("dn_session"):
            print_err(con, "Chế độ này cần cookie dn_session lưu sẵn trong cấu hình.")
            con.print(f"Chạy [bold {ACCENT}]python run.py set-cookie[/] rồi thử lại.")
            return 2

        if not force and not await _validate(settings, con):
            con.print("[grey58]Khởi động server vẫn được, nhưng request sẽ lỗi 401 cho tới khi cookie đúng.[/]")
            if con.is_terminal and not Confirm.ask("Vẫn khởi động?", default=False):
                return 1
    else:
        con.print(
            "[grey58]Cookie sẽ lấy từ API key của từng request — không kiểm tra trước khi khởi động.[/]"
        )

    app = create_app(settings, stats)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.host, settings.port)
    try:
        await site.start()
    except OSError as exc:
        print_err(con, f"Không mở được cổng {settings.port}: {exc}")
        await runner.cleanup()
        return 3

    local_base = f"http://{settings.host}:{settings.port}/v1"
    stats.log("ok", f"Server nghe tại {local_base}")

    tunnel = None
    if settings.tunnel != "none":
        try:
            with con.status(f"[grey58]Đang mở tunnel {settings.tunnel}…[/]", spinner="dots"):
                tunnel = await start_tunnel(
                    settings.tunnel, settings.port, settings.ngrok_authtoken, con
                )
            stats.tunnel_url = tunnel.url
            stats.tunnel_provider = tunnel.provider
            stats.log("up", f"Tunnel {tunnel.provider}: {tunnel.url}/v1")
        except TunnelError as exc:
            stats.log("error", f"Tunnel lỗi: {str(exc).splitlines()[0]}")
            print_err(con, str(exc))
            con.print("[grey58]Server vẫn chạy trong máy. Sửa tunnel rồi khởi động lại nếu cần.[/]")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    dashboard = Dashboard(stats, settings, api_key_hint(settings), con)
    try:
        with dashboard:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.8)
                except asyncio.TimeoutError:
                    continue
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        if tunnel:
            with con.status("[grey58]Đang đóng tunnel…[/]", spinner="dots"):
                await tunnel.stop()
        await site.stop()
        await runner.cleanup()
        print_ok(con, "Đã dừng server.")
    return 0


# ---------------------------------------------------------------- menu


def menu(settings: Settings) -> int:
    con = console()
    while True:
        if con.is_terminal:
            con.clear()
        print_banner(con, settings)
        con.print(
            Panel(
                Text.from_markup(MENU),
                title=f"[bold {ACCENT}]DN-AGENT BRIDGE[/]  [grey58]v{__version__}[/]",
                border_style="grey35",
                padding=(0, 2),
            )
        )
        con.print(
            f"[grey58]Cookie: {settings.masked_cookie()}   ·   Tunnel: {settings.tunnel}   ·   "
            f"Cổng: {settings.port}[/]"
        )
        choice = Prompt.ask(
            "[bold]Chọn[/]",
            choices=["0", "1", "2", "3", "4", "5", "6", "7"],
            default="1",
            show_choices=False,
        )

        if choice == "0":
            return 0
        if choice == "1":
            asyncio.run(run_server(settings))
        elif choice == "2":
            asyncio.run(cmd_set_cookie(settings, None))
        elif choice == "3":
            asyncio.run(cmd_check(settings))
        elif choice == "4":
            asyncio.run(cmd_models(settings))
        elif choice == "5":
            asyncio.run(cmd_chat(settings, None, None))
        elif choice == "7":
            asyncio.run(cmd_check_api(settings, None, None))
        elif choice == "6":
            con.print(
                kv_panel(
                    "CẤU HÌNH",
                    {
                        "File": str(CONFIG_PATH),
                        "Upstream": settings.base_url,
                        "Model mặc định": settings.default_model,
                        "Cookie lưu sẵn": settings.masked_cookie(),
                        "CSRF": "có" if settings.csrf else "không có",
                        "User-Agent": settings.user_agent,
                        "Turnstile": settings.turnstile_mode,
                        "Solver": settings.turnstile_solver_url,
                        "Sitekey": settings.turnstile_sitekey or "(tự lấy từ phiên)",
                        "Host": settings.host,
                        "Port": settings.port,
                        "API key": settings.masked_key(),
                        "Tunnel": settings.tunnel,
                        "Ngrok token": "có" if settings.ngrok_authtoken else "chưa có",
                    },
                )
            )
            Prompt.ask("[grey58]Nhấn Enter để quay lại[/]", default="", show_default=False)
        if choice in ("1", "3", "4", "5", "7"):
            Prompt.ask("[grey58]Nhấn Enter để quay lại menu[/]", default="", show_default=False)


# ---------------------------------------------------------------- argparse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dnagent",
        description="Biến dn-agent thành API tương thích OpenAI, kèm CLI màu và tunnel.",
    )
    parser.add_argument("--version", action="version", version=f"dnagent {__version__}")

    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Chạy server OpenAI-compatible")
    serve.add_argument("-H", "--host", default=None, help="Địa chỉ nghe (mặc định 127.0.0.1)")
    serve.add_argument("-p", "--port", type=int, default=None, help="Cổng (mặc định 8000)")
    serve.add_argument("--tunnel", choices=["none", "cloudflare", "ngrok"], default=None, help="Mở cổng ra internet")
    serve.add_argument("--api-key", default=None, help="API key tĩnh (mặc định: dùng cookie dn_session)")
    serve.add_argument(
        "--key-mode",
        choices=["passthrough", "both", "static", "none"],
        default=None,
        help="passthrough=token client gửi là cookie (mặc định), both, static, none",
    )
    serve.add_argument("--user-agent", default=None, help="User-Agent gửi lên dn-agent")
    serve.add_argument(
        "--turnstile",
        choices=["off", "challenge", "always"],
        default=None,
        help="off=tắt, challenge=chỉ giải khi bị chặn, always=giải mỗi request",
    )
    serve.add_argument("--turnstile-solver", default=None, help="URL Turnstile-Solver (mặc định http://127.0.0.1:5000)")
    serve.add_argument("--turnstile-sitekey", default=None, help="Sitekey Turnstile (mặc định tự lấy từ phiên)")
    serve.add_argument("--turnstile-url", default=None, help="Trang chứa Turnstile (mặc định base URL)")
    serve.add_argument("--model", default=None, help="Model mặc định")
    serve.add_argument("--cookie", default=None, help="Cookie dn_session (dán trực tiếp)")
    serve.add_argument("--csrf", default=None, help="Giá trị dn_csrf")
    serve.add_argument("--ngrok-token", default=None, help="Authtoken ngrok")
    serve.add_argument("--stateless", action="store_true", help="Không nối hội thoại, nhồi lịch sử vào prompt")
    serve.add_argument("--force", action="store_true", help="Khởi động dù cookie chưa kiểm tra được")

    cookie = sub.add_parser("set-cookie", aliases=["cookie"], help="Lưu cookie dn_session")
    cookie.add_argument("--value", default=None, help="Cookie dán trực tiếp (bỏ qua prompt)")

    sub.add_parser("check", help="Kiểm tra cookie còn sống không")

    models = sub.add_parser("models", help="Liệt kê model")
    models.add_argument("-m", "--model", default=None, help=argparse.SUPPRESS)

    check_api = sub.add_parser(
        "check-api", help="Kiểm tra một API key qua đúng luồng server (session + chat)"
    )
    check_api.add_argument("--api-key", dest="check_key", default=None, help="API key (cookie dn_session)")
    check_api.add_argument("-m", "--model", default=None, help="Model dùng để thử")

    chat = sub.add_parser("chat", help="Chat thử trong terminal")
    chat.add_argument("-m", "--model", default=None, help="Model dùng để chat")
    chat.add_argument("-s", "--system", default=None, help="System prompt")

    return parser


def _apply_args(settings: Settings, args: argparse.Namespace) -> Settings:
    for attr in (
        "host",
        "port",
        "api_key",
        "key_mode",
        "default_model",
        "ngrok_authtoken",
        "user_agent",
        "turnstile_mode",
        "turnstile_solver_url",
        "turnstile_sitekey",
        "turnstile_url",
    ):
        value = getattr(args, attr, None)
        if value not in (None, ""):
            setattr(settings, attr, value)
    if getattr(args, "tunnel", None):
        settings.tunnel = args.tunnel
    if getattr(args, "turnstile", None):
        settings.turnstile_mode = args.turnstile
    if getattr(args, "cookie", None):
        cookies = parse_cookies(args.cookie)
        settings.cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if cookies.get("dn_csrf"):
            settings.csrf = cookies["dn_csrf"]
    if getattr(args, "csrf", None):
        settings.csrf = args.csrf
    if getattr(args, "stateless", False):
        settings.stateless = True
    return settings


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = _apply_args(Settings.load(), args)
    settings.base_url = settings.base_url.rstrip("/")

    if args.command in ("serve",):
        if args.cookie:
            settings.save()
        try:
            return asyncio.run(run_server(settings, force=args.force))
        except KeyboardInterrupt:
            return 130
    if args.command in ("set-cookie", "cookie"):
        try:
            return asyncio.run(cmd_set_cookie(settings, args.value))
        except KeyboardInterrupt:
            return 130
    if args.command == "check":
        try:
            return asyncio.run(cmd_check(settings))
        except KeyboardInterrupt:
            return 130
    if args.command == "models":
        try:
            return asyncio.run(cmd_models(settings))
        except KeyboardInterrupt:
            return 130
    if args.command == "check-api":
        try:
            return asyncio.run(cmd_check_api(settings, args.check_key, args.model))
        except KeyboardInterrupt:
            return 130
    if args.command == "chat":
        try:
            return asyncio.run(cmd_chat(settings, args.model, args.system))
        except KeyboardInterrupt:
            return 130

    try:
        return menu(settings)
    except KeyboardInterrupt:
        return 130
