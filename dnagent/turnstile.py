"""Cầu nối tới Turnstile-Solver (https://github.com/Theyka/Turnstile-Solver).

Solver chạy riêng như một service:
    python api_solver.py --headless --useragent "<UA>" --port 5000

API:
    GET /turnstile?url=...&sitekey=...   -> {"task_id": "..."}
    GET /result?id=...                  -> {"value": "<token>", "elapsed_time": 7.6}
"""

from __future__ import annotations

import asyncio

import aiohttp


class TurnstileError(RuntimeError):
    pass


class TurnstileSolver:
    def __init__(
        self,
        base_url: str,
        timeout: float = 90.0,
        user_agent: str = "",
        poll_interval: float = 1.25,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = timeout
        self.user_agent = user_agent
        self.poll_interval = poll_interval

    async def solve(
        self,
        page_url: str,
        sitekey: str,
        *,
        action: str | None = None,
        cdata: str | None = None,
    ) -> str:
        if not self.base_url:
            raise TurnstileError("Chưa cấu hình URL của Turnstile-Solver.")
        if not sitekey:
            raise TurnstileError("Chưa có sitekey Turnstile.")

        params = {"url": page_url, "sitekey": sitekey}
        if action:
            params["action"] = action
        if cdata:
            params["cdata"] = cdata

        connector = aiohttp.TCPConnector(limit=4, ttl_dns_cache=300)
        timeout = aiohttp.ClientTimeout(total=self.timeout, connect=10)
        headers = {"Accept": "application/json"}
        if self.user_agent:
            headers["User-Agent"] = self.user_agent

        async with aiohttp.ClientSession(
            timeout=timeout, trust_env=True, connector=connector
        ) as session:
            try:
                async with session.get(
                    f"{self.base_url}/turnstile", params=params, headers=headers
                ) as resp:
                    body = await resp.text()
                    if resp.status != 200:
                        raise TurnstileError(
                            f"Solver trả HTTP {resp.status}: {body[:160]}"
                        )
                    data = await resp.json(content_type=None)
            except aiohttp.ClientError as exc:
                raise TurnstileError(
                    f"Không kết nối được solver tại {self.base_url} ({exc.__class__.__name__})."
                ) from exc

            task_id = str(data.get("task_id") or data.get("id") or "")
            if not task_id:
                raise TurnstileError(f"Solver không trả task_id: {str(data)[:160]}")

            deadline = asyncio.get_running_loop().time() + self.timeout
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(self.poll_interval)
                try:
                    async with session.get(
                        f"{self.base_url}/result", params={"id": task_id}, headers=headers
                    ) as resp:
                        payload = await resp.json(content_type=None)
                except (aiohttp.ClientError, ValueError):
                    continue

                value = payload.get("value") or payload.get("token")
                if isinstance(value, str) and value:
                    return value
                if payload.get("error"):
                    raise TurnstileError(f"Solver báo lỗi: {payload.get('error')}")

        raise TurnstileError("Hết thời gian chờ solver trả token Turnstile.")
