"""Local LLM dashboard: a chat page plus a live status panel for a llama.cpp server.

Run:  uvicorn app:app --host 0.0.0.0 --port 8080   (index.html must sit next to this file)
Python packages: fastapi uvicorn httpx psutil pypdf python-multipart   (+ python-kasa for an energy plug)

Settings come from the environment (for example /etc/llm-dashboard.env, loaded by systemd):
  LLAMA_URL       llama-server address              default http://127.0.0.1:8090
  LLAMA_API_KEY   llama-server API key (--api-key)  default none
  DASH_KEY        key the page asks for             default LLAMA_API_KEY
  MODEL_NAME      name shown on the Model card      default "Local model"
  SEARXNG_URL     SearXNG address for web search    default http://127.0.0.1:8888
  SERVICE_UNITS   systemd units to show             default llama-server,llm-dashboard,p100-power
  CHAT_DIR        where chats are saved             default ~/llm-dashboard/chats
  PLUG_IP, TAPO_EMAIL, TAPO_PASSWORD   optional TP-Link Tapo/Kasa energy plug (python-kasa)
  ENERGY_RATE     price per kWh for the cost figures, default 0.12
  FAN_SCRIPT      motherboard fan command taking "max" or "auto", run with sudo -n
                  default /usr/local/bin/llm-fans if it exists (needs a sudoers rule)
  FANCTL          ARCTIC fan controller command, default /usr/local/bin/fanctl (needs a sudoers rule)
                  The Fans card shows the ARCTIC channels when the fanctl daemon writes /run/fanctl/state.json
"""
import asyncio
import calendar
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path

import httpx
import psutil
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse

LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8090").rstrip("/")
LLAMA_KEY = os.environ.get("LLAMA_API_KEY", "")
DASH_KEY = os.environ.get("DASH_KEY", LLAMA_KEY)
MODEL_NAME = os.environ.get("MODEL_NAME", "Local model")
SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
SERVICE_UNITS = [u.strip() for u in os.environ.get(
    "SERVICE_UNITS", "llama-server,llm-dashboard,p100-power").split(",") if u.strip()]
CHAT_DIR = Path(os.environ.get("CHAT_DIR", str(Path.home() / "llm-dashboard" / "chats")))
PLUG_IP = os.environ.get("PLUG_IP", "")
TAPO_EMAIL = os.environ.get("TAPO_EMAIL", "")
TAPO_PASSWORD = os.environ.get("TAPO_PASSWORD", "")
ENERGY_RATE = float(os.environ.get("ENERGY_RATE", "0.12"))
FAN_SCRIPT = os.environ.get("FAN_SCRIPT", "/usr/local/bin/llm-fans" if Path("/usr/local/bin/llm-fans").exists() else "")
FANCTL = os.environ.get("FANCTL", "/usr/local/bin/fanctl")
ARCTIC_STATE = Path("/run/fanctl/state.json")

MAX_UPLOAD = 25 * 1024 * 1024   # bytes accepted per attached file
MAX_TEXT = 300_000              # characters kept per attached file
KEEP_DAYS = 400                 # days of energy history kept

HTML_PATH = Path(__file__).with_name("index.html")
CHAT_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR = CHAT_DIR.parent
ENERGY_FILE = DATA_DIR / "energy.json"
STATE_FILE = DATA_DIR / "state.json"
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

app = FastAPI()
_plug = {"dev": None}


def llama_headers():
    return {"Authorization": f"Bearer {LLAMA_KEY}"} if LLAMA_KEY else {}


def require_key(req: Request):
    if DASH_KEY and req.headers.get("x-dash-key") != DASH_KEY:
        raise HTTPException(status_code=401, detail="bad key")


def chat_path(cid: str) -> Path:
    if not ID_RE.fullmatch(cid):
        raise HTTPException(status_code=400, detail="bad chat id")
    return CHAT_DIR / f"{cid}.json"


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def today():
    return dt.date.today().isoformat()


# ---------------------------------------------------------------- machine stats

def gpus():
    if not shutil.which("nvidia-smi"):
        return []
    cmd = ["nvidia-smi",
           "--query-gpu=index,name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,power.limit",
           "--format=csv,noheader,nounits"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    rows = []
    for line in out.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 8:
            continue
        rows.append({"index": int(f[0]), "name": f[1], "temp": num(f[2]), "util": num(f[3]),
                     "mem_used": num(f[4]), "mem_total": num(f[5]),   # MiB
                     "power": num(f[6]), "power_limit": num(f[7])})
    return rows


def cpu_temp():
    temps = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
    for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
        if temps.get(key):
            return max(t.current for t in temps[key])
    return None


def fan_speeds():
    try:
        return [{"label": f.label or chip, "rpm": f.current}
                for chip, items in (psutil.sensors_fans() or {}).items() for f in items]
    except Exception:
        return []


def service_states():
    out = []
    for unit in SERVICE_UNITS:
        try:
            r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=3)
            state = r.stdout.strip() or "unknown"
        except Exception:
            state = "unknown"
        out.append({"name": unit, "state": state})
    return out


async def llama_status():
    info = {"name": MODEL_NAME, "state": "offline", "slots": 0, "busy": 0, "ctx_used": 0, "ctx_total": 0}
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            h = await c.get(f"{LLAMA_URL}/health", headers=llama_headers())
            if h.status_code == 503:
                info["state"] = "loading"
                return info
            if h.status_code != 200:
                return info
            info["state"] = "ready"
            r = await c.get(f"{LLAMA_URL}/slots", headers=llama_headers())
            if r.status_code == 200:
                slots = r.json()
                info["slots"] = len(slots)
                info["busy"] = sum(1 for s in slots if s.get("is_processing"))
                info["ctx_total"] = max((s.get("n_ctx") or 0 for s in slots), default=0)
                info["ctx_used"] = sum((s.get("n_past") or 0) for s in slots)
    except Exception:
        pass
    return info


# Why the machine last stopped: the power buttons record a reason first; a "running" marker
# left from an earlier boot means it stopped without warning.
def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        return ""


def init_boot_state():
    st = read_json(STATE_FILE, {})
    bid = boot_id()
    if st.get("boot_id") == bid:
        prev = st.get("prev_stop", "Unknown")
    elif st.get("reason") in ("dashboard restart", "dashboard shutdown"):
        prev = st["reason"].capitalize()
    elif st.get("reason") == "running":
        prev = "Unexpected stop (power loss or crash)"
    else:
        prev = "Unknown"
    write_json(STATE_FILE, {"boot_id": bid, "reason": "running", "prev_stop": prev})
    return prev


BOOT_PREV_STOP = init_boot_state()


# ---------------------------------------------------------------- energy plug (optional)

async def plug_power():
    if not (PLUG_IP and TAPO_EMAIL):
        return {"error": "no plug configured"}
    try:
        from kasa import Credentials, Discover, Module
        if _plug["dev"] is None:
            _plug["dev"] = await Discover.discover_single(
                PLUG_IP, credentials=Credentials(TAPO_EMAIL, TAPO_PASSWORD))
        dev = _plug["dev"]
        await dev.update()
        energy = dev.modules.get(Module.Energy)
        if energy is None:
            return {"error": "plug has no energy meter"}
        return {"name": dev.alias, "on": dev.is_on,
                "watts": energy.current_consumption, "today_kwh": energy.consumption_today}
    except Exception as e:   # plug offline, wrong login, python-kasa missing
        _plug["dev"] = None
        return {"error": str(e)[:120]}


def energy_info(kwh_today):
    """Keeps a kWh figure per day and works out cost at ENERGY_RATE."""
    st = read_json(ENERGY_FILE, {"days": {}})
    days = st.setdefault("days", {})
    if kwh_today is not None:
        days[today()] = kwh_today
        for d in sorted(days)[:-KEEP_DAYS]:
            del days[d]
        write_json(ENERGY_FILE, st)
    now = dt.date.today()
    month = now.strftime("%Y-%m")
    month_kwh = sum(v for d, v in days.items() if d.startswith(month))
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    return {"rate": ENERGY_RATE,
            "cost_today": round((kwh_today or 0) * ENERGY_RATE, 2),
            "month_kwh": round(month_kwh, 2),
            "month_cost": round(month_kwh * ENERGY_RATE, 2),
            "month_projected": round(month_kwh * ENERGY_RATE / now.day * days_in_month, 2)}


# ---------------------------------------------------------------- page and stats

@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PATH.read_text(encoding="utf-8")


@app.get("/api/stats")
async def stats(req: Request):
    require_key(req)
    vm, sw, du = psutil.virtual_memory(), psutil.swap_memory(), psutil.disk_usage("/")
    freq = psutil.cpu_freq()
    try:
        plug = await asyncio.wait_for(plug_power(), 6)
    except asyncio.TimeoutError:
        plug = {"error": "plug timed out"}
    if not plug.get("error"):
        plug.update(energy_info(plug.get("today_kwh")))
    return {
        "cpu": {"percent": psutil.cpu_percent(None), "threads": psutil.cpu_count(), "temp": cpu_temp(),
                "freq": freq.current if freq else None, "load": list(os.getloadavg())},
        "mem": {"used": vm.used, "total": vm.total, "percent": vm.percent,
                "swap_used": sw.used, "swap_total": sw.total},
        "disk": {"used": du.used, "total": du.total, "percent": du.percent},
        "uptime": time.time() - psutil.boot_time(),
        "boot": {"time": dt.datetime.fromtimestamp(psutil.boot_time()).strftime("%b %d, %H:%M"),
                 "prev_stop": BOOT_PREV_STOP},
        "gpus": gpus(),
        "plug": plug,
        "fans": fan_speeds(),
        "fan_control": bool(FAN_SCRIPT),
        "arctic": read_json(ARCTIC_STATE, None),
        "services": service_states(),
        "model": await llama_status(),
    }


# ---------------------------------------------------------------- attachments: PDFs and text files become plain text

@app.post("/api/extract")
async def extract(req: Request, file: UploadFile = File(...)):
    require_key(req)
    data = await file.read()
    name = file.filename or "file"
    if len(data) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail=f"{name} is larger than 25 MB")
    pages = None
    if name.lower().endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            pages = len(reader.pages)
            text = "\n\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"Could not read {name}: {str(e)[:120]}")
        if not text.strip():
            raise HTTPException(status_code=422, detail=f"{name} has no selectable text (it may be scanned). Attach page images instead.")
    else:
        if b"\x00" in data[:8192]:
            raise HTTPException(status_code=422, detail=f"{name} is a binary file. Export it as PDF or text first.")
        text = data.decode("utf-8", errors="replace")
    return {"name": name, "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT, "pages": pages}


# ---------------------------------------------------------------- saved chats (one JSON file per chat)

@app.get("/api/chats")
def list_chats(req: Request):
    require_key(req)
    items = []
    for p in CHAT_DIR.glob("*.json"):
        d = read_json(p, None)
        if d and "id" in d:
            items.append({"id": d["id"], "title": d.get("title", "New chat"), "updated": d.get("updated", 0)})
    return sorted(items, key=lambda x: x["updated"], reverse=True)


@app.get("/api/chats/{cid}")
def get_chat(cid: str, req: Request):
    require_key(req)
    p = chat_path(cid)
    if not p.exists():
        raise HTTPException(status_code=404, detail="no such chat")
    return json.loads(p.read_text(encoding="utf-8"))


@app.put("/api/chats/{cid}")
async def put_chat(cid: str, req: Request):
    require_key(req)
    p = chat_path(cid)
    body = await req.json()
    messages = body.get("messages", [])
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="messages must be a list")
    data = {"id": cid, "title": str(body.get("title") or "New chat")[:80], "messages": messages, "updated": time.time()}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    return {"ok": True, "updated": data["updated"]}


@app.delete("/api/chats/{cid}")
def delete_chat(cid: str, req: Request):
    require_key(req)
    chat_path(cid).unlink(missing_ok=True)
    return {"ok": True}


# ---------------------------------------------------------------- machine power and fans (need sudoers rules)

POWER_CMDS = {"shutdown": "poweroff", "restart": "reboot"}


@app.post("/api/power/{action}")
def power(action: str, req: Request):
    require_key(req)
    if action not in POWER_CMDS:
        raise HTTPException(status_code=404, detail="unknown action")
    write_json(STATE_FILE, {**read_json(STATE_FILE, {}),
                            "reason": "dashboard " + ("restart" if action == "restart" else "shutdown")})
    # short delay so this reply reaches the browser first
    subprocess.Popen(["sh", "-c", f"sleep 2; sudo -n /usr/bin/systemctl {POWER_CMDS[action]}"])
    return {"ok": True, "action": action}


@app.post("/api/fans/{mode}")
def fan_mode(mode: str, req: Request):
    require_key(req)
    if not FAN_SCRIPT:
        raise HTTPException(status_code=404, detail="FAN_SCRIPT is not set")
    if mode not in ("max", "auto"):
        raise HTTPException(status_code=404, detail="unknown mode")
    r = subprocess.run(["sudo", "-n", FAN_SCRIPT, mode], capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=(r.stderr or "fan command failed").strip()[:200])
    return {"ok": True, "mode": mode}


# ARCTIC 10-channel fan controller: name a channel, or set it to auto or a fixed percent (runs fanctl via sudo)

def run_fanctl(*args):
    r = subprocess.run(["sudo", "-n", FANCTL, *args], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=(r.stderr or "fan command failed").strip()[:200])


@app.post("/api/arctic/{channel}")
async def arctic_set(channel: int, req: Request):
    require_key(req)
    if not 1 <= channel <= 10:
        raise HTTPException(status_code=404, detail="bad channel")
    body = await req.json()
    if "name" in body:
        run_fanctl("name", str(channel), re.sub(r"[^A-Za-z0-9 _.]", "", str(body["name"])).strip()[:32])
    if "mode" in body:
        if body["mode"] == "auto":
            run_fanctl("set", str(channel), "auto")
        else:
            try:
                pct = int(body.get("pct", 50))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="bad percent")
            run_fanctl("set", str(channel), str(max(20, min(100, pct))))
    return {"ok": True}


# ---------------------------------------------------------------- web search and chat

class _PageText(HTMLParser):
    """Visible text of an HTML page, skipping scripts and styles."""
    SKIP = {"script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data.strip())


async def read_page(url: str, limit: int = 3000) -> str:
    async with httpx.AsyncClient(timeout=10, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (LLM dashboard)"}) as c:
        r = await c.get(url)
    if "html" not in r.headers.get("content-type", ""):
        return ""
    p = _PageText()
    p.feed(r.text)
    return " ".join(p.parts)[:limit]


async def web_search(query: str, count: int = 4):
    # SearXNG must have the json format enabled in settings.yml
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{SEARXNG_URL}/search", params={"q": query, "format": "json"})
        r.raise_for_status()
        results = r.json().get("results", [])[:count]
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "content": x.get("content", "")} for x in results]


def last_user_text(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if p.get("type") == "text")
            return c or ""
    return ""


async def needs_search(question: str) -> bool:
    """Asks the model whether the question needs current information from the web."""
    if not question.strip():
        return False
    body = {"messages": [{"role": "user", "content": (
                "Decide whether answering the question below needs current information from the internet, "
                "such as today's weather, news, prices, schedules, or recent events. "
                "Reply with only YES or NO.\n\nQuestion: " + question)}],
            "max_tokens": 4, "temperature": 0, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"{LLAMA_URL}/v1/chat/completions", json=body, headers=llama_headers())
        r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip().upper().startswith("YES")


@app.post("/api/chat")
async def chat(req: Request):
    require_key(req)
    body = await req.json()
    body["stream"] = True
    sources, note = [], None
    # the end of the message is the user's own words; attached file text comes first
    question = last_user_text(body.get("messages", []))
    try:
        use_web = await needs_search(question[-1000:])
    except Exception:
        use_web = False
    if use_web:
        try:
            sources = await web_search(question[-300:])
        except Exception as e:
            note = f"Web search failed: {str(e)[:120]}"
        if sources:
            top = sources[:2]   # read the top two pages; fall back to the snippet if a page fails
            pages = await asyncio.gather(*(read_page(s["url"]) for s in top), return_exceptions=True)
            for s, text in zip(top, pages):
                s["page"] = text if isinstance(text, str) else ""
            results = "\n\n".join(f"[{i}] {s['title']}\nURL: {s['url']}\n{s.get('page') or s['content']}"
                                  for i, s in enumerate(sources, 1))
            system = ("Answer the user's question using the web search results below. "
                      "Do not write a sources list or [n] markers, because the page lists the sources separately. "
                      "If the results do not answer the question, say so.\n\n" + results)
        else:
            system = "Web search returned no usable results. Say that you could not check the web for this answer."
        body["messages"] = [{"role": "system", "content": system}] + body.get("messages", [])

    client = httpx.AsyncClient(timeout=None)
    upstream = await client.send(
        client.build_request("POST", f"{LLAMA_URL}/v1/chat/completions", json=body, headers=llama_headers()),
        stream=True)

    async def relay():
        try:
            if use_web:   # first event: the sources, before the answer streams
                shown = [{k: v for k, v in s.items() if k != "page"} for s in sources]
                yield f"data: {json.dumps({'search': {'sources': shown, 'note': note}})}\n\n".encode()
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(relay(), status_code=upstream.status_code,
                             media_type=upstream.headers.get("content-type", "text/event-stream"))
