"""FastAPI application for the local web UI.

The frontend (static/index.html) is a self-contained page that talks to the
api/ endpoints below; the contract it consumes is documented in its source.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .manager import SearchManager, SiteStore, is_cn_site
from .settings import SettingsStore, check_credential

STATIC_DIR = Path(__file__).parent / "static"

SSE_POLL_INTERVAL = 0.12
SSE_PING_INTERVAL = 15.0


class SearchRequest(BaseModel):
    username: str
    scope: str = "all"
    sites: list[str] | None = None
    timeout: int = 60
    proxy: str = ""
    nsfw: bool = False


class CredentialRequest(BaseModel):
    cookie: str = ""


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message}}, status_code=status)


def _sse(event: str, data: dict, event_id: int | None = None) -> str:
    lines = [f"event: {event}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def create_app(store: SiteStore | None = None, settings: SettingsStore | None = None) -> FastAPI:
    store = store or SiteStore()
    settings = settings or SettingsStore()
    manager = SearchManager(store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        running = manager.current_record()
        if running is not None and running.state == "running":
            running.stop()

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/api/sites")
    async def api_sites():
        if not store.wait(30):
            return _error(503, "站点清单还没加载好，请稍后刷新重试")
        sites = [
            {
                "name": name,
                "home": site.url_home,
                "cn": is_cn_site(site),
                "nsfw": site.is_nsfw,
                "login_hint": False,
            }
            for name, site in store.get().items()
        ]
        return {"sites": sites}

    @app.get("/api/search")
    async def api_search_current():
        record = manager.current_record()
        return {"search": record.view() if record else None}

    @app.get("/api/settings")
    async def api_settings():
        return settings.view()

    @app.put("/api/settings/credentials/{name}")
    async def api_credential_save(name: str, request: CredentialRequest):
        if name not in settings.view()["credentials"]:
            return _error(404, "不支持的平台")
        cookie = (request.cookie or "").strip()
        settings.set_credential(name, cookie)
        return {"saved": bool(cookie), **settings.view()}

    @app.post("/api/settings/credentials/{name}/test")
    async def api_credential_test(name: str):
        if name not in settings.view()["credentials"]:
            return _error(404, "不支持的平台")
        cookie = settings.get_credential(name)
        if not cookie:
            return _error(400, "先保存 Cookie 再检测")
        ok, message = check_credential(name, cookie)
        settings.record_test(name, ok, message)
        return {"ok": ok, "message": message}

    @app.get("/api/search/{search_id}/correlation")
    async def api_search_correlation(search_id: str):
        record = manager.get(search_id)
        if record is None:
            return _error(404, "找不到这次查询")
        return {"correlation": record.correlation}

    @app.post("/api/search")
    async def api_search_start(request: SearchRequest):
        username = (request.username or "").strip()
        if not username:
            return _error(400, "先输入一个用户名或邮箱")
        if re.search(r"\s", username):
            return _error(400, "用户名里不能有空格")
        timeout = min(120, max(5, int(request.timeout or 60)))
        picked = [name for name in (request.sites or []) if name]
        try:
            record = manager.start(
                username,
                request.scope,
                picked or None,
                timeout,
                (request.proxy or "").strip() or None,
                bool(request.nsfw),
            )
        except ValueError as error:
            return _error(400, str(error))
        return {"search": record.view()}

    @app.post("/api/search/{search_id}/stop")
    async def api_search_stop(search_id: str):
        record = manager.get(search_id)
        if record is None:
            return _error(404, "找不到这次查询")
        if record.state == "running":
            record.stop()
        return {"search": record.view()}

    @app.get("/api/search/{search_id}/events")
    async def api_search_events(search_id: str, request: Request):
        record = manager.get(search_id)
        if record is None:
            return _error(404, "找不到这次查询")

        # 断线重连时浏览器自动带上 Last-Event-ID，以它为准
        last_event_id = request.headers.get("last-event-id")
        raw = last_event_id if last_event_id is not None else request.query_params.get("after", "0")
        try:
            cursor = int(raw)
        except ValueError:
            cursor = 0

        async def stream():
            nonlocal cursor
            last_ping = time.monotonic()
            while True:
                entries, finished = record.snapshot(cursor)
                for entry in entries:
                    cursor = entry["seq"]
                    yield _sse("result", entry, event_id=entry["seq"])
                if finished:
                    yield _sse("end", {"state": record.state, "elapsed": round(record.elapsed(), 1)})
                    return
                now = time.monotonic()
                if now - last_ping > SSE_PING_INTERVAL:
                    yield ": ping\n\n"
                    last_ping = now
                await asyncio.sleep(SSE_POLL_INTERVAL)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    if (STATIC_DIR / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

        @app.get("/")
        async def index():
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    return app
