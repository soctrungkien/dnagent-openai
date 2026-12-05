"""HTTP server tương thích OpenAI, chuyển tiếp sang dn-agent."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from typing import Any
from urllib.parse import unquote

import aiohttp
from aiohttp import web

from . import __version__
from .config import (
    FALLBACK_MODEL_INFO,
    Settings,
    cookies_from_token,
    model_spec,
    resolve_model,
    turnstile_enabled,
)
from .convert import (
    BadRequest,
    ConversationCache,
    build_upstream_payload,
    estimate_tokens,
    extract_conversation_id,
    extract_text,
    extract_usage,
    new_completion_id,
)
from .stats import Stats
from .turnstile import TurnstileError, TurnstileSolver
from .upstream import FRIENDLY_ERRORS, Credentials, DNAgentClient, UpstreamError


def openai_error(
    status: int,
    message: str,
    *,
    err_type: str = "invalid_request_error",
    code: str | None = None,
    param: str | None = None,
) -> web.Response:
    return web.json_response(
        {
            "error": {
                "message": message,
                "type": err_type,
                "param": param,
                "code": code or err_type,
            }
        },
        status=status,
    )


def _map_status(status: int) -> int:
    if status in (400, 401, 403, 404, 429):
        return status
    if status == 413:
        return 413
    return 502


def _is_csrf_error(exc: UpstreamError) -> bool:
    """403 do CSRF (không phải do phiên chết) — có thể xin token mới rồi thử lại."""
    if exc.status != 403:
        return False
    if "csrf" in exc.code.lower():
        return True
    message = exc.message.strip().lower()
    # Câu thông báo chung cho 403 nào cũng nhắc dn_csrf -> chỉ thử lại khi lỗi thật sự về CSRF.
    if message == FRIENDLY_ERRORS[403].strip().lower():
        return False
    return "csrf" in message


class BridgeApp:
    def __init__(self, settings: Settings, stats: Stats):
        self.settings = settings
        self.stats = stats
        self.cache = ConversationCache()
        self.client = DNAgentClient(settings)
        self.client.proxies.log = lambda level, message: self.stats.log(level, message)
        self._models_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self.solver: TurnstileSolver | None = (
            TurnstileSolver(
                settings.turnstile_solver_url,
                settings.turnstile_timeout,
                settings.user_agent,
            )
            if turnstile_enabled(settings)
            else None
        )
        self._sitekey: str = settings.turnstile_sitekey

    # ------------------------------------------------------------ middleware
    @web.middleware
    async def middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.method == "OPTIONS":
            response: web.StreamResponse = web.Response(status=204)
        else:
            try:
                response = await handler(request)
            except web.HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - trả JSON thay vì trang lỗi HTML
                self.stats.errors += 1
                self.stats.log("error", f"Lỗi nội bộ: {exc.__class__.__name__}")
                response = openai_error(500, f"Lỗi nội bộ: {exc.__class__.__name__}", err_type="server_error")

        response.headers.setdefault("Access-Control-Allow-Origin", "*")
        response.headers.setdefault("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key")
        response.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        response.headers.setdefault("Access-Control-Expose-Headers", "X-Request-Id")
        return response

    def _token(self, request: web.Request) -> str:
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = request.headers.get("X-API-Key", "").strip()
        return unquote(token).strip()

    def _resolve_credentials(self, request: web.Request) -> tuple[bool, Credentials | None]:
        """Xác thực và dựng cookie cho request này.

        Chế độ mặc định (passthrough): API key client gửi lên chính là cookie,
        server không lưu cookie nào.
        """
        mode = self.settings.key_mode
        token = self._token(request)

        if mode == "none":
            return True, None

        if mode in ("passthrough", "both"):
            if token and self.settings.api_key and mode == "both":
                if secrets.compare_digest(token, self.settings.api_key):
                    return True, None  # dùng cookie trong cấu hình
            if token:
                cookies = cookies_from_token(token)
                if cookies.get("dn_session"):
                    return True, Credentials(
                        cookies=cookies,
                        csrf=cookies.get("dn_csrf", ""),
                        user_agent=request.headers.get("X-DN-User-Agent", "").strip()
                        or self.settings.user_agent,
                    )
            return False, None

        # static
        if token and self.settings.api_key and secrets.compare_digest(token, self.settings.api_key):
            return True, None
        return False, None

    def _auth_error(self) -> web.Response:
        if self.settings.key_mode == "passthrough":
            hint = (
                "Gửi API key chính là cookie dn_session: "
                "Authorization: Bearer <dn_session>. Server không lưu cookie."
            )
        elif self.settings.key_mode == "both":
            hint = (
                "Gửi Bearer <dn_session> (dùng cookie của bạn) "
                "hoặc API key tĩnh đã cấu hình."
            )
        elif self.settings.key_mode == "static" and not self.settings.api_key:
            hint = "Chưa cấu hình API key tĩnh (--api-key / DN_API_KEY)."
        else:
            hint = "API key không đúng."
        return openai_error(401, hint, err_type="authentication_error", code="invalid_api_key")

    # ------------------------------------------------------------ routes
    def build(self) -> web.Application:
        app = web.Application(middlewares=[self.middleware], client_max_size=16 * 1024 * 1024)
        app["bridge"] = self
        app.router.add_get("/", self.index)
        app.router.add_get("/health", self.health)
        app.router.add_get("/v1/models", self.list_models)
        app.router.add_get("/models", self.list_models)
        app.router.add_post("/v1/chat/completions", self.chat_completions)
        app.router.add_post("/chat/completions", self.chat_completions)
        app.router.add_post("/v1/completions", self.completions)
        app.router.add_post("/completions", self.completions)
        app.router.add_route("OPTIONS", "/{tail:.*}", self.preflight)
        return app

    async def preflight(self, request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def index(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "name": "dn-agent OpenAI bridge",
                "version": __version__,
                "openai_compatible": True,
                "base_url": "/v1",
                "models": [m["id"] for m in FALLBACK_MODEL_INFO],
                "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/completions", "/health"],
            }
        )

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "uptime": round(self.stats.uptime, 1),
                "requests": self.stats.requests,
                "errors": self.stats.errors,
                "tunnel": self.stats.tunnel_url,
                "proxy": self._proxy_summary(),
            }
        )

    def _proxy_summary(self) -> dict[str, Any]:
        pool = self.client.proxies
        status = pool.status()
        return {
            "mode": status["mode"],
            "strategy": status["strategy"],
            "alive": status["alive"],
            "total": status["total"],
            "refresh_interval": status["refresh_interval"],
            "fallback_direct": status["fallback_direct"],
        }

    async def list_models(self, request: web.Request) -> web.Response:
        ok, _creds = self._resolve_credentials(request)
        if not ok:
            return self._auth_error()

        # Danh mục do bridge định nghĩa: mỗi mức suy luận là một model riêng.
        return web.json_response(
            {"object": "list", "data": [dict(item) for item in FALLBACK_MODEL_INFO]}
        )

    # ------------------------------------------------------------ chat
    async def chat_completions(self, request: web.Request) -> web.StreamResponse:
        ok, creds = self._resolve_credentials(request)
        if not ok:
            return self._auth_error()

        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return openai_error(400, "Body phải là JSON hợp lệ.", code="invalid_json")
        if not isinstance(body, dict):
            return openai_error(400, "'messages' không hợp lệ.", param="messages")
        return await self.handle_chat(request, body, creds)

    async def handle_chat(
        self, request: web.Request, body: dict[str, Any], creds: Credentials | None = None
    ) -> web.StreamResponse:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return openai_error(400, "Thiếu 'messages'.", param="messages")

        model = resolve_model(body.get("model"), self.settings.default_model)
        spec = model_spec(model)
        model = spec.id  # id client đã chọn, dùng để trả lại trong response
        stream = bool(body.get("stream"))
        self.stats.last_model = model

        scope = creds.fingerprint if creds else "default"
        has_history = len(messages) > 1
        history_key = ConversationCache.key(model, messages[:-1], scope)
        conversation_id = None
        if not self.settings.stateless and has_history:
            conversation_id = self.cache.get(history_key)

        try:
            payload, counted_text = build_upstream_payload(
                body,
                model=spec.upstream,
                conversation_id=conversation_id,
                default_reasoning=spec.reasoning,
            )
        except BadRequest as exc:
            return openai_error(400, exc.message, code=exc.code, param=exc.param)

        started = time.perf_counter()
        request_id = uuid.uuid4().hex[:12]

        # Lấy event đầu trước khi mở stream để lỗi 401/403 trả về đúng mã HTTP.
        try:
            events, first_event = await self._open_upstream(payload, creds)
        except UpstreamError as exc:
            self.stats.errors += 1
            self.stats.log("error", f"Upstream {exc.status}: {exc.message[:120]}")
            return openai_error(_map_status(exc.status), exc.message, err_type="upstream_error", code=exc.code)

        completion_id = new_completion_id()
        created = int(time.time())
        prompt_tokens = estimate_tokens(counted_text)

        if stream:
            return await self._stream_response(
                request,
                events,
                first_event,
                completion_id=completion_id,
                created=created,
                model=model,
                messages=messages,
                history_key=history_key,
                prompt_tokens=prompt_tokens,
                started=started,
                include_usage=bool((body.get("stream_options") or {}).get("include_usage")),
                request_id=request_id,
                scope=scope,
            )
        return await self._full_response(
            events,
            first_event,
            completion_id=completion_id,
            created=created,
            model=model,
            messages=messages,
            history_key=history_key,
            prompt_tokens=prompt_tokens,
            started=started,
            request_id=request_id,
            scope=scope,
        )

    async def _open_upstream(
        self, payload: dict[str, Any], creds: Credentials | None
    ) -> tuple[Any, dict[str, Any]]:
        """Mở stream upstream: thử lại lỗi tạm thời và xử lý thử thách Turnstile."""
        if creds is None:
            creds = Credentials(use_base=True)

        # Passthrough: API key chỉ có dn_session, phải tự lấy dn_csrf cho phiên này.
        creds = await self.client.prepare(creds)

        if self.settings.turnstile_mode == "always" and self.solver and not creds.turnstile_token:
            creds.turnstile_token = await self._solve_turnstile(creds)

        attempt = 0
        solved_challenge = False
        retried_csrf = False

        while True:
            events = self.client.chat_stream(payload, creds)
            try:
                first_event = await events.__anext__()
                return events, first_event
            except StopAsyncIteration:
                await events.aclose()
                raise UpstreamError(
                    502, "dn-agent đóng kết nối mà không trả dữ liệu.", "upstream_error"
                ) from None
            except UpstreamError as exc:
                await events.aclose()

                # CSRF hết hạn / bị xoay: xin token mới cho đúng phiên rồi thử lại.
                if not retried_csrf and _is_csrf_error(exc):
                    retried_csrf = True
                    await self.client.refresh_csrf(creds)
                    self.stats.log("warn", "CSRF bị từ chối — đã xin lại token cho phiên, thử lại.")
                    continue

                if exc.code == "cloudflare_challenge" and self.solver and not solved_challenge:
                    solved_challenge = True
                    try:
                        creds.turnstile_token = await self._solve_turnstile(creds)
                        self.stats.log("warn", "Gặp thử thách Cloudflare — đã giải Turnstile, thử lại.")
                        continue
                    except TurnstileError as terr:
                        self.stats.log("error", f"Turnstile: {str(terr)[:140]}")
                        raise exc

                if exc.status in (502, 503, 504) and attempt < 2:
                    attempt += 1
                    await asyncio.sleep(0.35 * attempt)
                    continue
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                await events.aclose()
                if attempt < 2:
                    attempt += 1
                    await asyncio.sleep(0.35 * attempt)
                    continue
                raise UpstreamError(
                    504, "dn-agent không phản hồi kịp. Kiểm tra mạng rồi thử lại.", "upstream_timeout"
                ) from exc

    async def _solve_turnstile(self, creds: Credentials) -> str:
        if not self.solver:
            raise TurnstileError("Solver chưa bật.")
        sitekey = self._sitekey
        if not sitekey and creds.session:
            try:
                info = await self.client.session_info(creds)
                sitekey = str(info.get("turnstileSiteKey") or "")
                self._sitekey = sitekey
            except UpstreamError:
                sitekey = ""
        if not sitekey:
            raise TurnstileError(
                "Không lấy được sitekey Turnstile. Đặt --turnstile-sitekey hoặc kiểm tra cookie."
            )
        page_url = self.settings.turnstile_url or (self.settings.base_url + "/")
        return await self.solver.solve(page_url, sitekey)

    async def _stream_response(
        self,
        request: web.Request,
        events: Any,
        first_event: dict[str, Any],
        *,
        completion_id: str,
        created: int,
        model: str,
        messages: list[dict[str, Any]],
        history_key: str,
        prompt_tokens: int,
        started: float,
        include_usage: bool,
        request_id: str,
        scope: str,
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Request-Id": request_id,
            },
        )
        await response.prepare(request)
        self.stats.streams += 1

        # Phần đầu của mọi chunk là cố định -> đóng gói sẵn, mỗi delta chỉ nối thêm JSON nhỏ.
        head = (
            f'data: {{"id":"{completion_id}","object":"chat.completion.chunk",'
            f'"created":{created},"model":{json.dumps(model, ensure_ascii=False)},"choices":[{{"index":0,"delta":'
        ).encode()

        def pack(delta: dict[str, Any], finish: str | None = None) -> bytes:
            return (
                head
                + json.dumps(delta, ensure_ascii=False).encode()
                + f',"finish_reason":{json.dumps(finish)}}}]}}\n\n'.encode()
            )

        parts: list[str] = []
        conversation_id: str | None = None
        upstream_usage: tuple[int, int] | None = None
        first_token_at: float | None = None

        try:
            await response.write(pack({"role": "assistant", "content": ""}))

            event = first_event
            while True:
                etype = str(event.get("type") or event.get("event") or "").lower()
                if etype == "meta":
                    conversation_id = extract_conversation_id(event) or conversation_id
                elif etype in ("delta", ""):
                    text = extract_text(event)
                    if text:
                        if first_token_at is None:
                            first_token_at = time.perf_counter()
                        parts.append(text)
                        await response.write(pack({"content": text}))
                elif etype == "done":
                    conversation_id = extract_conversation_id(event) or conversation_id
                    upstream_usage = extract_usage(event) or upstream_usage
                    break

                try:
                    event = await events.__anext__()
                except StopAsyncIteration:
                    break

            full_text = "".join(parts)
            completion_tokens = estimate_tokens(full_text)
            if upstream_usage:
                prompt_tokens = max(prompt_tokens, upstream_usage[0])
                completion_tokens = upstream_usage[1] or completion_tokens

            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            }
            await response.write(pack({}, finish="stop"))

            if include_usage:
                await response.write(
                    b"data: "
                    + json.dumps(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [],
                            "usage": usage,
                        },
                        ensure_ascii=False,
                    ).encode()
                    + b"\n\n"
                )

            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()

            self.stats.add_usage(prompt_tokens, completion_tokens)
            self._remember(conversation_id, model, messages, full_text, history_key, scope)
            elapsed = time.perf_counter() - started
            ttft = (first_token_at - started) if first_token_at else elapsed
            self.stats.log(
                "req",
                f"{request_id} · {model} · stream · {completion_tokens} tok · "
                f"first {ttft:.2f}s · {elapsed:.1f}s",
            )
        except (ConnectionResetError, asyncio.CancelledError):
            self.stats.log("warn", "Client ngắt kết nối giữa chừng.")
            raise
        finally:
            await events.aclose()

        return response

    async def _full_response(
        self,
        events: Any,
        first_event: dict[str, Any],
        *,
        completion_id: str,
        created: int,
        model: str,
        messages: list[dict[str, Any]],
        history_key: str,
        prompt_tokens: int,
        started: float,
        request_id: str,
        scope: str,
    ) -> web.Response:
        parts: list[str] = []
        conversation_id: str | None = None
        upstream_usage: tuple[int, int] | None = None

        try:
            event = first_event
            while True:
                etype = str(event.get("type") or event.get("event") or "").lower()
                if etype == "meta":
                    conversation_id = extract_conversation_id(event) or conversation_id
                elif etype in ("delta", ""):
                    text = extract_text(event)
                    if text:
                        parts.append(text)
                elif etype == "done":
                    conversation_id = extract_conversation_id(event) or conversation_id
                    upstream_usage = extract_usage(event) or upstream_usage
                    break
                try:
                    event = await events.__anext__()
                except StopAsyncIteration:
                    break
        except UpstreamError as exc:
            self.stats.errors += 1
            self.stats.log("error", f"Upstream {exc.status}: {exc.message[:120]}")
            return openai_error(_map_status(exc.status), exc.message, err_type="upstream_error", code=exc.code)
        finally:
            await events.aclose()

        full_text = "".join(parts)
        completion_tokens = estimate_tokens(full_text)
        if upstream_usage:
            prompt_tokens = max(prompt_tokens, upstream_usage[0])
            completion_tokens = upstream_usage[1] or completion_tokens

        self.stats.add_usage(prompt_tokens, completion_tokens)
        self._remember(conversation_id, model, messages, full_text, history_key, scope)
        elapsed = time.perf_counter() - started
        self.stats.log(
            "req", f"{request_id} · {model} · full · {completion_tokens} tok · {elapsed:.1f}s"
        )

        return web.json_response(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": full_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
            headers={"X-Request-Id": request_id},
        )

    def _remember(
        self,
        conversation_id: str | None,
        model: str,
        messages: list[dict[str, Any]],
        full_text: str,
        history_key: str,
        scope: str,
    ) -> None:
        if not conversation_id or self.settings.stateless:
            return
        if len(messages) > 1:
            self.cache.put(history_key, conversation_id)
        next_messages = list(messages) + [{"role": "assistant", "content": full_text}]
        self.cache.put(ConversationCache.key(model, next_messages, scope), conversation_id)
        # (khoá đã bao gồm scope phiên nên không lẫn giữa các tài khoản)

    # ------------------------------------------------------------ completions cũ
    async def completions(self, request: web.Request) -> web.StreamResponse:
        ok, creds = self._resolve_credentials(request)
        if not ok:
            return self._auth_error()
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return openai_error(400, "Body phải là JSON hợp lệ.")

        prompt = body.get("prompt") or ""
        if isinstance(prompt, list):
            prompt = prompt[0] if prompt else ""
        text = str(prompt)

        chat_body = {
            "model": body.get("model"),
            "messages": [{"role": "user", "content": text}],
            "stream": bool(body.get("stream")),
        }
        return await self.handle_chat(request, chat_body, creds)


async def start_client(app: web.Application) -> None:
    client: DNAgentClient = app["bridge"].client
    await client.start()
    await client.warmup()


async def stop_client(app: web.Application) -> None:
    await app["bridge"].client.close()


def create_app(settings: Settings, stats: Stats) -> web.Application:
    bridge = BridgeApp(settings, stats)
    app = bridge.build()
    app.on_startup.append(start_client)
    app.on_cleanup.append(stop_client)
    return app
