"""Mock dn-agent để test bridge mà không cần cookie thật.

Chạy: python tools/mock_upstream.py [port]
Cookie hợp lệ: dn_session=demo
"""

from __future__ import annotations

import asyncio
import json
import sys

from aiohttp import web

STATE: dict[str, object] = {"chats": [], "counter": 0, "flaky": 0}


def authed(request: web.Request) -> bool:
    cookie = request.headers.get("Cookie", "")
    return "dn_session=demo" in cookie


async def session(request: web.Request) -> web.Response:
    if not authed(request):
        return web.json_response({"authenticated": False, "user": None})
    return web.json_response(
        {
            "authenticated": True,
            "user": {"id": "u_1", "email": "demo@example.com", "name": "Demo", "plan": "premium"},
            "needsOnboarding": False,
        }
    )


async def models(request: web.Request) -> web.Response:
    if not authed(request):
        return web.json_response({"error": {"code": "unauthenticated", "message": "Authentication required."}}, status=401)
    return web.json_response(
        {
            "models": [
                {"id": "dn-agent-flash", "displayName": "DN-AGENT Flash", "description": "Nhanh"},
                {"id": "dn-agent-pro", "displayName": "DN-AGENT Pro", "description": "Cân bằng"},
                {"id": "dn-agent-max", "displayName": "DN-AGENT Max", "description": "Sâu"},
                {"id": "dn-agent-coder", "displayName": "DN-AGENT Coder", "description": "Code"},
            ]
        }
    )


async def chat(request: web.Request) -> web.StreamResponse:
    if not authed(request):
        return web.json_response(
            {"error": {"code": "unauthenticated", "message": "Authentication required."}}, status=401
        )
    body = await request.json()

    # Giả lập lỗi tạm thời để test cơ chế thử lại: 2 lần đầu trả 503.
    if str(body.get("content") or "").startswith("[flaky]"):
        STATE["flaky"] = int(STATE["flaky"]) + 1  # type: ignore[arg-type]
        if int(STATE["flaky"]) <= 2:  # type: ignore[arg-type]
            return web.json_response({"error": {"code": "unavailable", "message": "tạm lỗi"}}, status=503)

    STATE["chats"].append(body)  # type: ignore[union-attr]
    STATE["counter"] = int(STATE["counter"]) + 1  # type: ignore[arg-type]
    conv = body.get("conversationId") or f"conv-{STATE['counter']}"

    prompt = str(body.get("content") or "")
    if body.get("conversationId"):
        answer = f"Tiếp mạch hội thoại {conv}. Bạn vừa nói: {prompt[-60:]}"
    else:
        answer = f"Chào bạn, mình là DN-AGENT. Bạn vừa nói: {prompt[:80]}"

    response = web.StreamResponse(
        headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-cache"}
    )
    await response.prepare(request)
    await response.write(
        (json.dumps({"type": "meta", "conversationId": conv, "reasoning": body.get("reasoning")}) + "\n").encode()
    )
    await asyncio.sleep(0.05)
    chunks = [answer[i : i + 9] for i in range(0, len(answer), 9)]
    for chunk in chunks:
        await response.write((json.dumps({"type": "delta", "text": chunk}) + "\n").encode())
        await asyncio.sleep(0.02)
    await response.write(
        (
            json.dumps(
                {
                    "type": "done",
                    "conversationId": conv,
                    "usage": {"inputTokens": len(prompt) // 3, "outputTokens": len(answer) // 3},
                }
            )
            + "\n"
        ).encode()
    )
    await response.write_eof()
    return response


async def debug(request: web.Request) -> web.Response:
    return web.json_response({"chats": STATE["chats"], "count": len(STATE["chats"])})  # type: ignore[arg-type]


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9911
    app = web.Application()
    app.router.add_get("/api/auth/session", session)
    app.router.add_get("/api/models", models)
    app.router.add_post("/api/chat", chat)
    app.router.add_get("/_debug", debug)
    print(f"mock dn-agent on http://127.0.0.1:{port} (cookie dn_session=demo)", flush=True)
    web.run_app(app, host="127.0.0.1", port=port, access_log=None)


if __name__ == "__main__":
    main()
