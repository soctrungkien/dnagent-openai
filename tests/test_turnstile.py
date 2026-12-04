import pytest
from aiohttp import web

from dnagent.turnstile import TurnstileError, TurnstileSolver


async def _serve(app: web.Application):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, port


async def test_solver_creates_task_and_polls_result():
    polls = {"n": 0}

    async def start(request: web.Request) -> web.Response:
        assert request.query["url"] == "https://dn-agent.vercel.app/"
        assert request.query["sitekey"] == "0xSITE"
        return web.json_response({"task_id": "task-1"})

    async def result(request: web.Request) -> web.Response:
        assert request.query["id"] == "task-1"
        polls["n"] += 1
        if polls["n"] < 2:
            return web.json_response({})
        return web.json_response({"value": "TOKEN-123", "elapsed_time": 1.2})

    app = web.Application()
    app.router.add_get("/turnstile", start)
    app.router.add_get("/result", result)
    runner, port = await _serve(app)
    try:
        solver = TurnstileSolver(f"http://127.0.0.1:{port}", timeout=5, poll_interval=0.01)
        token = await solver.solve("https://dn-agent.vercel.app/", "0xSITE")
        assert token == "TOKEN-123"
        assert polls["n"] >= 2
    finally:
        await runner.cleanup()


async def test_solver_reports_missing_sitekey():
    solver = TurnstileSolver("http://127.0.0.1:9", timeout=2)
    with pytest.raises(TurnstileError):
        await solver.solve("https://x/", "")
