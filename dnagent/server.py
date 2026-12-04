"""HTTP server tương thích OpenAI, chuyển tiếp sang dn-agent."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any

from aiohttp import web

from .config import FALLBACK_MODEL_INFO, Settings, resolve_model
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
from .upstream import DNAgentClient, UpstreamError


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


class BridgeApp:
    def __init__(self, settings: Settings, stats: Stats):
        self.settings = settings
        self.stats = stats
        self.cache = ConversationCache()
        self.client = DNAgentClient(settings)
        self._models_cache: tuple[float, list[dict[str, Any]]] | None = None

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

    def _authorized(self, request: web.Request) -> bool:
        if not self.settings.api_key:
            return True
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = request.headers.get("X-API-Key", "").strip()
        return bool(token) and secrets.compare_digest(token, self.settings.api_key)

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
                "version": "1.0.0",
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
            }
        )

    async def list_models(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return openai_error(401, "API key không đúng.", err_type="authentication_error", code="invalid_api_key")

        now = time.time()
        if self._models_cache and now - self._models_cache[0] < 60:
            items = self._models_cache[1]
        else:
            items = list(FALLBACK_MODEL_INFO)
            try:
                upstream = await self.client.models()
                if upstream:
                    items = upstream
            except UpstreamError:
                pass
            except Exception:  # noqa: BLE001 - danh sách model không được làm sập server
                pass
            self._models_cache = (now, items)

        data = [
            {
                "id": item["id"],
                "object": "model",
                "created": item.get("created", 1700000000),
                "owned_by": "dn-agent",
                "name": item.get("name", item["id"]),
                "description": item.get("description", ""),
            }
            for item in items
        ]
        return web.json_response({"object": "list", "data": data})

    # ------------------------------------------------------------ chat
    async def chat_completions(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return openai_error(401, "API key không đúng.", err_type="authentication_error", code="invalid_api_key")

        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return openai_error(400, "Body phải là JSON hợp lệ.", code="invalid_json")
        if not isinstance(body, dict):
            return openai_error(400, "'messages' không hợp lệ.", param="messages")
        return await self.handle_chat(request, body)

    async def handle_chat(self, request: web.Request, body: dict[str, Any]) -> web.StreamResponse:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return openai_error(400, "Thiếu 'messages'.", param="messages")

        model = resolve_model(body.get("model"), self.settings.default_model)
        stream = bool(body.get("stream"))
        self.stats.last_model = model

        has_history = len(messages) > 1
        history_key = ConversationCache.key(model, messages[:-1])
        conversation_id = None
        if not self.settings.stateless and has_history:
            conversation_id = self.cache.get(history_key)

        try:
            payload, counted_text = build_upstream_payload(
                body, model=model, conversation_id=conversation_id
            )
        except BadRequest as exc:
            return openai_error(400, exc.message, code=exc.code, param=exc.param)

        started = time.perf_counter()
        events = self.client.chat_stream(payload)

        # Lấy event đầu trước khi mở stream để lỗi 401/403 trả về đúng mã HTTP.
        try:
            first_event: dict[str, Any] | None = await events.__anext__()
        except StopAsyncIteration:
            return openai_error(502, "dn-agent đóng kết nối mà không trả dữ liệu.", err_type="upstream_error")
        except UpstreamError as exc:
            await events.aclose()
            self.stats.errors += 1
            self.stats.log("error", f"Upstream {exc.status}: {exc.message[:120]}")
            return openai_error(_map_status(exc.status), exc.message, err_type="upstream_error", code=exc.code)
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            await events.aclose()
            self.stats.errors += 1
            self.stats.log("error", f"Không gọi được dn-agent: {exc.__class__.__name__}")
            return openai_error(502, "Không gọi được dn-agent. Kiểm tra mạng rồi thử lại.", err_type="upstream_error")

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
        )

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
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        self.stats.streams += 1

        def pack(delta: dict[str, Any], finish: str | None = None, usage: dict[str, Any] | None = None) -> bytes:
            chunk: dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if usage is not None:
                chunk["usage"] = usage
            return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()

        parts: list[str] = []
        conversation_id: str | None = None
        upstream_usage: tuple[int, int] | None = None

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
            self._remember(conversation_id, model, messages, full_text, history_key)
            elapsed = time.perf_counter() - started
            self.stats.log(
                "req",
                f"chat · {model} · stream · {completion_tokens} tok · {elapsed:.1f}s",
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
        self._remember(conversation_id, model, messages, full_text, history_key)
        elapsed = time.perf_counter() - started
        self.stats.log("req", f"chat · {model} · full · {completion_tokens} tok · {elapsed:.1f}s")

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
            }
        )

    def _remember(
        self,
        conversation_id: str | None,
        model: str,
        messages: list[dict[str, Any]],
        full_text: str,
        history_key: str,
    ) -> None:
        if not conversation_id or self.settings.stateless:
            return
        if len(messages) > 1:
            self.cache.put(history_key, conversation_id)
        next_messages = list(messages) + [{"role": "assistant", "content": full_text}]
        self.cache.put(ConversationCache.key(model, next_messages), conversation_id)

    # ------------------------------------------------------------ completions cũ
    async def completions(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return openai_error(401, "API key không đúng.", err_type="authentication_error")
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
        return await self.handle_chat(request, chat_body)


async def start_client(app: web.Application) -> None:
    await app["bridge"].client.start()


async def stop_client(app: web.Application) -> None:
    await app["bridge"].client.close()


def create_app(settings: Settings, stats: Stats) -> web.Application:
    bridge = BridgeApp(settings, stats)
    app = bridge.build()
    app.on_startup.append(start_client)
    app.on_cleanup.append(stop_client)
    return app
