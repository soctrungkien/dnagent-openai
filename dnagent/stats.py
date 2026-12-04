"""Số liệu chạy server để CLI hiển thị."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class LogEntry:
    at: float
    level: str
    message: str


@dataclass
class Stats:
    started_at: float = field(default_factory=time.time)
    requests: int = 0
    streams: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    last_model: str = ""
    tunnel_url: str = ""
    tunnel_provider: str = ""
    logs: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=120))

    def log(self, level: str, message: str) -> None:
        self.logs.append(LogEntry(time.time(), level, message))

    @property
    def uptime(self) -> float:
        return time.time() - self.started_at

    def add_usage(self, prompt: int, completion: int) -> None:
        self.prompt_tokens += max(0, prompt)
        self.completion_tokens += max(0, completion)


def human_int(value: int) -> str:
    if value < 1000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}k".replace(".0k", "k")
    return f"{value / 1_000_000:.1f}M"


def human_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
