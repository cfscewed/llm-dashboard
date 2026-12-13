"""Agent tab in the 8080 dashboard (added by dash_agent_v1).

The page talks to the local OpenCode server (opencode-agent.service, 127.0.0.1:4096) through
this proxy, so the OpenCode password never reaches the browser and the dashboard's own key
check (require_key) guards every call that can change files or run commands.

app.py calls setup(globals()) once.

Settings (environment, from /etc/systemd/system/llm-dashboard.service.d/agent.conf):
  OPENCODE_URL       default http://127.0.0.1:4096
  OPENCODE_PASSWORD  the opencode server password (/etc/opencode-agent.env)
  AGENT_PROJECTS     folder for new agent projects, default ~/agent-projects
"""
import base64
import os
import re
import secrets
import time
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static" / "agent"
STATIC_FILES = {"agent_tab.js": "text/javascript", "agent_tab.css": "text/css"}
OC_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096").rstrip("/")
OC_PASS = os.environ.get("OPENCODE_PASSWORD", "")
PROJECTS = Path(os.environ.get("AGENT_PROJECTS", str(Path.home() / "agent-projects"))).expanduser()
# Only these OpenCode API areas are reachable through the proxy.
ALLOWED = re.compile(r"^(info|session|model|agent|permission|provider)(/|$)")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")
TICKET_TTL = 12 * 3600

D = {}            # app.py's globals (require_key)
TICKETS = {}      # event-stream ticket -> expiry time


def setup(app_globals):
    D.update(app_globals)
    PROJECTS.mkdir(parents=True, exist_ok=True)
    app = app_globals["app"]
    app.add_api_route("/static/agent/{name}", static_file, methods=["GET"])
    app.add_api_route("/api/agent/status", status, methods=["GET"])
    app.add_api_route("/api/agent/ticket", ticket, methods=["POST"])
    app.add_api_route("/api/agent/events", events, methods=["GET"])
    app.add_api_route("/api/agent/projects", projects, methods=["GET"])
    app.add_api_route("/api/agent/projects", new_project, methods=["POST"])
    app.add_api_route("/api/agent/oc/{path:path}", proxy, methods=["GET", "POST", "PATCH", "DELETE"])


def _check(req: Request):
    fn = D.get("require_key")
    if fn:
        fn(req)


def _auth():
    tok = base64.b64encode(f"opencode:{OC_PASS}".encode()).decode()
    return {"Authorization": f"Basic {tok}"} if OC_PASS else {}


async def static_file(name: str):
    if name not in STATIC_FILES or not (STATIC_DIR / name).is_file():
        raise HTTPException(404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name],
                        headers={"Cache-Control": "no-cache"})


async def status():
    """Unauthenticated: is the OpenCode server up (no data beyond its version)."""
    try:
        async with httpx.AsyncClient(timeout=4) as c:
            r = await c.get(f"{OC_URL}/api/info", headers=_auth())
        if r.status_code == 200:
            return {"ok": True, "version": (r.json() or {}).get("version")}
        return {"ok": False, "error": f"OpenCode server answered HTTP {r.status_code}"}
    except Exception as e:
        return {"ok": False, "error": f"OpenCode server not reachable ({type(e).__name__})"}


async def ticket(req: Request):
    """The browser's EventSource/fetch stream can't reuse the page's key header, so it gets a ticket."""
    _check(req)
    now = time.time()
    for k in [k for k, v in TICKETS.items() if v < now]:
        TICKETS.pop(k, None)
    t = secrets.token_urlsafe(24)
    TICKETS[t] = now + TICKET_TTL
    return {"ticket": t}


async def events(t: str = ""):
    if TICKETS.get(t, 0) < time.time():
        raise HTTPException(401, "ticket expired")

    async def gen():
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=None)) as c:
            async with c.stream("GET", f"{OC_URL}/api/event", headers=_auth()) as r:
                if r.status_code != 200:
                    yield f"event: proxy.error\ndata: {{\"status\": {r.status_code}}}\n\n".encode()
                    return
                async for chunk in r.aiter_raw():
                    yield chunk

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def projects(req: Request):
    _check(req)
    items = []
    for p in sorted(PROJECTS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if p.is_dir() and not p.name.startswith("."):
            items.append({"name": p.name, "path": str(p)})
    return {"home": str(PROJECTS), "projects": items}


async def new_project(req: Request):
    """Makes (or reuses) a folder for a task: a plain name goes under AGENT_PROJECTS; an absolute
    path must already exist inside your home folder."""
    _check(req)
    body = await req.json()
    raw = str(body.get("folder", "")).strip()
    if raw.startswith("/") or raw.startswith("~"):
        p = Path(raw).expanduser().resolve()
        if not str(p).startswith(str(Path.home())) or not p.is_dir():
            raise HTTPException(400, "Use a folder that exists inside your home folder")
    else:
        if not NAME_RE.match(raw):
            raise HTTPException(400, "Use letters, numbers, dot, dash, underscore or space")
        p = PROJECTS / raw
        p.mkdir(parents=True, exist_ok=True)
    return {"path": str(p)}


async def proxy(path: str, req: Request):
    _check(req)
    if not ALLOWED.match(path):
        raise HTTPException(404)
    body = await req.body()
    headers = {**_auth()}
    if body:
        headers["Content-Type"] = "application/json"
    url = f"{OC_URL}/api/{path}"
    if req.url.query:
        url += "?" + req.url.query
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.request(req.method, url, content=body or None, headers=headers)
    except Exception as e:
        return JSONResponse({"error": f"OpenCode server not reachable ({type(e).__name__})"}, status_code=502)
    return Response(r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"))
