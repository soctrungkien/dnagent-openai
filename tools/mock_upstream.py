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
TASKS: dict[str, dict[str, int]] = {}


def cookies_of(request: web.Request) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in request.headers.get("Cookie", "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep:
            out[name.strip()] = value.strip()
    return out


def authed(request: web.Request) -> bool:
    return cookies_of(request).get("dn_session") == "demo"


async def session(request: web.Request) -> web.Response:
    if not authed(request):
        return web.json_response({"authenticated": False, "user": None})
    resp = web.json_response(
        {
            "authenticated": True,
            "user": {"id": "u_1", "email": "demo@example.com", "name": "Demo", "plan": "premium"},
            "needsOnboarding": False,
            "turnstileSiteKey": "0xMOCK-SITEKEY",
        }
    )
    # Giống dn-agent: phát dn_csrf nếu client chưa có, để bridge tự lấy được.
    if not cookies_of(request).get("dn_csrf"):
        resp.headers.add("Set-Cookie", "dn_csrf=MOCK-MINTED-CSRF; Path=/; SameSite=Lax")
    return resp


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
    # dn-agent kiểm tra CSRF kiểu double-submit: cookie dn_csrf phải khớp header.
    cookies = cookies_of(request)
    if not cookies.get("dn_csrf"):
        return web.json_response(
            {"error": {"code": "csrf_missing", "message": "Missing csrf token"}}, status=403
        )
    if request.headers.get("X-CSRF-Token", "") != cookies["dn_csrf"]:
        return web.json_response(
            {"error": {"code": "csrf_invalid", "message": "Invalid csrf token"}}, status=403
        )

    body = await request.json()

    # Giả lập thử thách Cloudflare: chưa có token Turnstile thì trả 403.
    if str(body.get("content") or "").startswith("[challenge]") and not request.headers.get(
        "cf-turnstile-response"
    ):
        return web.json_response(
            {"error": {"code": "challenge", "message": "Just a moment..."}},
            status=403,
            headers={"cf-mitigated": "challenge"},
        )

    # Giả lập lỗi tạm thời để test cơ chế thử lại: 2 lần đầu trả 503.
    if str(body.get("content") or "").startswith("[flaky]"):
        STATE["flaky"] = int(STATE["flaky"]) + 1  # type: ignore[arg-type]
        if int(STATE["flaky"]) <= 2:  # type: ignore[arg-type]
            return web.json_response({"error": {"code": "unavailable", "message": "tạm lỗi"}}, status=503)

    STATE["chats"].append(  # type: ignore[union-attr]
        {
            "body": body,
            "ua": request.headers.get("User-Agent", ""),
            "cookie": request.headers.get("Cookie", ""),
            "turnstile": request.headers.get("cf-turnstile-response", ""),
        }
    )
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


async def turnstile_start(request: web.Request) -> web.Response:
    task_id = f"task-{len(TASKS) + 1}"
    TASKS[task_id] = {"polls": 0}
    return web.json_response({"task_id": task_id})


async def turnstile_result(request: web.Request) -> web.Response:
    task = TASKS.get(request.query.get("id", ""))
    if not task:
        return web.json_response({"error": "unknown task"}, status=404)
    task["polls"] += 1
    if task["polls"] < 2:
        return web.json_response({})
    return web.json_response({"value": "TS-TOKEN-OK", "elapsed_time": 0.2})


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9911
    app = web.Application()
    app.router.add_get("/api/auth/session", session)
    app.router.add_get("/api/models", models)
    app.router.add_post("/api/chat", chat)
    app.router.add_get("/_debug", debug)
    app.router.add_get("/turnstile", turnstile_start)
    app.router.add_get("/result", turnstile_result)
    print(f"mock dn-agent on http://127.0.0.1:{port} (cookie dn_session=demo)", flush=True)
    web.run_app(app, host="127.0.0.1", port=port, access_log=None)


if __name__ == "__main__":
    main()
