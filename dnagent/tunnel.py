"""Mở cổng ra internet bằng Cloudflare Quick Tunnel hoặc ngrok."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import stat
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TransferSpeedColumn

from .config import BIN_DIR

# Bỏ qua api.trycloudflare.com (đó là endpoint điều khiển, không phải URL tunnel).
CF_URL_RE = re.compile(r"https://(?!api\.)[-a-z0-9]+\.trycloudflare\.com")
NGROK_URL_RE = re.compile(r"https://[-a-z0-9.]+\.(?:ngrok-free\.app|ngrok\.app|ngrok\.io)")

FATAL_MARKERS = (
    "failed to request quick Tunnel",
    "failed to start tunnel",
    "failed to serve tunnel",
)

CF_ASSETS = {
    ("linux", "x86_64"): "cloudflared-linux-amd64",
    ("linux", "amd64"): "cloudflared-linux-amd64",
    ("linux", "aarch64"): "cloudflared-linux-arm64",
    ("linux", "arm64"): "cloudflared-linux-arm64",
    ("darwin", "x86_64"): "cloudflared-darwin-amd64",
    ("darwin", "arm64"): "cloudflared-darwin-arm64",
    ("windows", "amd64"): "cloudflared-windows-amd64.exe",
    ("windows", "x86_64"): "cloudflared-windows-amd64.exe",
}

NGROK_ASSETS = {
    ("linux", "x86_64"): "ngrok-v3-stable-linux-amd64.zip",
    ("linux", "aarch64"): "ngrok-v3-stable-linux-arm64.zip",
    ("darwin", "x86_64"): "ngrok-v3-stable-darwin-amd64.zip",
    ("darwin", "arm64"): "ngrok-v3-stable-darwin-arm64.zip",
    ("windows", "amd64"): "ngrok-v3-stable-windows-amd64.zip",
}


class TunnelError(RuntimeError):
    pass


@dataclass
class Tunnel:
    provider: str
    url: str
    process: asyncio.subprocess.Process | None = None
    drain: asyncio.Task[None] | None = None
    _log: list[str] = field(default_factory=list)

    async def stop(self) -> None:
        if self.drain:
            self.drain.cancel()
            try:
                await self.drain
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.process and self.process.returncode is None:
            try:
                self.process.terminate()
                await asyncio.wait_for(self.process.wait(), timeout=6)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass


def _platform_key() -> tuple[str, str]:
    system = platform.system().lower()
    if system == "windows":
        system = "windows"
    elif system == "darwin":
        system = "darwin"
    else:
        system = "linux"
    return system, platform.machine().lower()


def _bin_path(name: str) -> Path:
    suffix = ".exe" if sys.platform.startswith("win") else ""
    return BIN_DIR / (name + suffix)


def _is_executable(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


async def _download(url: str, target: Path, console: Console, label: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, sock_read=120), trust_env=True
    ) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise TunnelError(f"Tải {label} thất bại (HTTP {resp.status}). Kiểm tra mạng rồi thử lại.")
            total = int(resp.headers.get("Content-Length") or 0)
            with Progress(
                "[cyan]{task.description}",
                BarColumn(bar_width=34),
                DownloadColumn(),
                TransferSpeedColumn(),
                console=console,
                transient=True,
            ) as progress:
                task = progress.add_task(f"Đang tải {label}", total=total or None)
                with tmp.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(1024 * 256):
                        fh.write(chunk)
                        progress.advance(task, len(chunk))
    tmp.replace(target)


async def ensure_cloudflared(console: Console) -> Path:
    existing = shutil.which("cloudflared")
    if existing:
        return Path(existing)
    path = _bin_path("cloudflared")
    if _is_executable(path):
        return path

    system, arch = _platform_key()
    asset = CF_ASSETS.get((system, arch))
    if not asset:
        raise TunnelError(f"Không có bản cloudflared cho {system}/{arch}.")
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
    console.print("[grey58]Chưa có cloudflared, đang tải bản chính thức…[/]")
    await _download(url, path, console, "cloudflared")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


async def ensure_ngrok(console: Console) -> Path:
    existing = shutil.which("ngrok")
    if existing:
        return Path(existing)
    path = _bin_path("ngrok")
    if _is_executable(path):
        return path

    system, arch = _platform_key()
    asset = NGROK_ASSETS.get((system, arch))
    if not asset:
        raise TunnelError(f"Không có bản ngrok cho {system}/{arch}.")
    url = f"https://bin.equinox.io/c/bNyj1mQVY4c/{asset}"
    archive = BIN_DIR / asset
    console.print("[grey58]Chưa có ngrok, đang tải bản chính thức…[/]")
    await _download(url, archive, console, "ngrok")
    try:
        with zipfile.ZipFile(archive) as zf:
            member = next((n for n in zf.namelist() if n.lower().endswith(("ngrok", "ngrok.exe"))), None)
            if not member:
                raise TunnelError("Gói ngrok tải về không đúng định dạng.")
            with zf.open(member) as src, path.open("wb") as dst:
                dst.write(src.read())
    finally:
        archive.unlink(missing_ok=True)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


async def _pump(
    process: asyncio.subprocess.Process,
    on_line: Any,
    sink: list[str],
) -> None:
    assert process.stdout is not None
    while True:
        raw = await process.stdout.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").rstrip()
        if not line:
            continue
        sink.append(line)
        del sink[:-200]
        on_line(line)


async def _wait_for_url(
    tunnel: Tunnel,
    pattern: re.Pattern[str],
    *,
    timeout: float = 90.0,
) -> str:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for line in tunnel._log:
            match = pattern.search(line)
            if match:
                return match.group(0)
            if any(marker.lower() in line.lower() for marker in FATAL_MARKERS):
                raise TunnelError("Không mở được tunnel:\n" + "\n".join(tunnel._log[-4:]))
        if tunnel.process and tunnel.process.returncode is not None:
            break
        await asyncio.sleep(0.4)
    tail = "\n".join(tunnel._log[-6:])
    raise TunnelError(f"Không lấy được địa chỉ tunnel.\n{tail}")


async def start_cloudflare(port: int, console: Console) -> Tunnel:
    binary = await ensure_cloudflared(console)
    cmd = [
        str(binary),
        "tunnel",
        "--url",
        f"http://127.0.0.1:{port}",
        "--no-autoupdate",
        "--loglevel",
        "info",
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    tunnel = Tunnel("cloudflare", "", process)
    tunnel.drain = asyncio.create_task(_pump(process, lambda _line: None, tunnel._log))
    url = await _wait_for_url(tunnel, CF_URL_RE)
    tunnel.url = url
    return tunnel


async def start_ngrok(port: int, authtoken: str, console: Console) -> Tunnel:
    if not authtoken:
        raise TunnelError(
            "ngrok cần authtoken. Lấy tại https://dashboard.ngrok.com/get-started/your-authtoken "
            "rồi đặt NGROK_AUTHTOKEN (hoặc truyền --ngrok-token khi chạy serve)."
        )
    binary = await ensure_ngrok(console)
    env = dict(os.environ)
    env["NGROK_AUTHTOKEN"] = authtoken
    cmd = [str(binary), "http", str(port), "--log", "stdout", "--log-format", "json", "--color", "false"]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    tunnel = Tunnel("ngrok", "", process)
    tunnel.drain = asyncio.create_task(_pump(process, lambda _line: None, tunnel._log))
    url = await _wait_for_url(tunnel, NGROK_URL_RE)
    tunnel.url = url
    return tunnel


async def start_tunnel(provider: str, port: int, authtoken: str, console: Console) -> Tunnel:
    provider = provider.lower().strip()
    if provider == "cloudflare":
        return await start_cloudflare(port, console)
    if provider == "ngrok":
        return await start_ngrok(port, authtoken, console)
    raise TunnelError(f"Provider '{provider}' không hỗ trợ. Dùng: cloudflare | ngrok.")
