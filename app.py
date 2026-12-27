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
from pathlib import Path

import httpx
import psutil
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8080")
LLAMA_KEY = os.environ.get("LLAMA_API_KEY", "")
DASH_KEY = os.environ.get("DASH_KEY", LLAMA_KEY)
PLUG_IP = os.environ.get("PLUG_IP", "")
TAPO_EMAIL = os.environ.get("TAPO_EMAIL", "")
TAPO_PASSWORD = os.environ.get("TAPO_PASSWORD", "")
CHAT_DIR = Path(os.environ.get("CHAT_DIR", str(Path.home() / "llm-dashboard" / "chats")))
SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888")

MAX_UPLOAD = 25 * 1024 * 1024   # bytes accepted per file
MAX_TEXT = 300_000              # characters kept per file

HTML_PATH = Path(__file__).with_name("index.html")
CHAT_DIR.mkdir(parents=True, exist_ok=True)
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

app = FastAPI()
_plug = {"dev": None}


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


def gpus():
    if not shutil.which("nvidia-smi"):
        return []
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,temperature.gpu,utilization.gpu,"
        "memory.used,memory.total,power.draw,power.limit,fan.speed",
        "--format=csv,noheader,nounits",
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    rows = []
    for line in out.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        rows.append({
            "index": int(f[0]),
            "name": f[1],
            "temp": num(f[2]),
            "util": num(f[3]),
            "mem_used": num(f[4]),   # MiB
            "mem_total": num(f[5]),  # MiB
            "power": num(f[6]),
            "power_limit": num(f[7]),
            "fan": f[8],
        })
    return rows


def cpu_temp():
    temps = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
    for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
        if temps.get(key):
            return max(t.current for t in temps[key])
    return None


async def plug_power():
    if not (PLUG_IP and TAPO_EMAIL):
        return {"error": "plug not configured"}
    try:
        from kasa import Credentials, Discover, Module

        if _plug["dev"] is None:
            creds = Credentials(TAPO_EMAIL, TAPO_PASSWORD)
            _plug["dev"] = await Discover.discover_single(PLUG_IP, credentials=creds)
        dev = _plug["dev"]
        await dev.update()
        energy = dev.modules.get(Module.Energy)
        if energy is None:
            return {"error": "device has no energy module"}
        return {
            "name": dev.alias,
            "on": dev.is_on,
            "watts": energy.current_consumption,
            "today_kwh": energy.consumption_today,
        }
    except Exception as e:  # plug offline, wrong login, etc.
        _plug["dev"] = None
        return {"error": str(e)[:120]}


# ---- time-of-use electricity cost ----
# $ per kWh from the GVEC time-of-use schedule.
TOU_SUMMER = {"economy": 0.0537, "normal": 0.0694, "peak": 0.2060}   # June 1 - Sept 30
TOU_OTHER = {"economy": 0.0602, "normal": 0.0869}                    # Oct 1 - May 31
ENERGY_FILE = CHAT_DIR.parent / "energy.json"


def tou_tier(now):
    m = now.hour * 60 + now.minute
    if m >= 1381 or m <= 420:                       # 11:01 p.m. to 7:00 a.m.
        return "economy"
    if 6 <= now.month <= 9 and 901 <= m <= 1140:    # 3:01 p.m. to 7:00 p.m., summer only
        return "peak"
    return "normal"


def tou_rate(tier, month):
    return (TOU_SUMMER if 6 <= month <= 9 else TOU_OTHER).get(tier, 0.0)


def tou_info(kwh_today):
    now = dt.datetime.now()
    tier = tou_tier(now)
    today = now.date().isoformat()
    month = now.strftime("%Y-%m")
    try:
        st = json.loads(ENERGY_FILE.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    st.setdefault("months", {})
    if st.get("date") != today:
        st = {"date": today, "last_kwh": 0.0, "by_tier": {"economy": 0.0, "normal": 0.0, "peak": 0.0}, "months": st["months"]}
    if kwh_today is not None:
        delta = kwh_today - st["last_kwh"]
        if delta > 0:
            st["by_tier"][tier] += delta   # energy used since the last reading, billed at the current tier
            rec = st["months"].setdefault(month, {"kwh": 0.0, "cost": 0.0})
            rec["kwh"] += delta
            rec["cost"] += delta * tou_rate(tier, now.month)
        st["last_kwh"] = kwh_today
        ENERGY_FILE.write_text(json.dumps(st), encoding="utf-8")
    cost = sum(kwh * tou_rate(t, now.month) for t, kwh in st["by_tier"].items())
    rec = st["months"].get(month, {"kwh": 0.0, "cost": 0.0})
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    projected = rec["cost"] / now.day * days_in_month
    return {
        "tier": tier,
        "rate_now": tou_rate(tier, now.month),
        "cost_today": round(cost, 4),
        "month_kwh": round(rec["kwh"], 2),
        "month_cost": round(rec["cost"], 2),
        "month_projected": round(projected, 2),
    }


def fan_speeds():
    try:
        out = []
        for chip, items in (psutil.sensors_fans() or {}).items():
            for f in items:
                out.append({"label": f.label or chip, "rpm": f.current})
        return out
    except Exception:
        return []


# ---- status panel helpers ----

SERVICE_UNITS = ["llama-server", "llm-dashboard", "p100-power"]
MODEL_NAME = os.environ.get("MODEL_NAME", "Qwen3.8-27B Q6_K")
RAPL = Path("/sys/class/powercap/intel-rapl:0")   # CPU package energy counter (Intel)
STATE_FILE = CHAT_DIR.parent / "state.json"
_rapl_last = {"t": None, "e": None}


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


SLOT_TOKEN_KEYS = ("n_past", "n_tokens", "n_cache_tokens", "n_ctx_used", "tokens_cached", "n_prompt_tokens_cache")


def slot_tokens(s: dict):
    """Tokens currently held in a slot's cache. Field names differ between llama.cpp versions."""
    for k in SLOT_TOKEN_KEYS:
        v = s.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    for k in ("cache", "kv", "prompt_cache", "prompt"):
        v = s.get(k)
        if isinstance(v, dict):
            for kk in ("n_tokens", "n_past", "size"):
                if isinstance(v.get(kk), (int, float)):
                    return int(v[kk])
    return None


def get_np_mode():
    try:
        m = re.search(r"^LLAMA_MODE=(\d)", Path("/etc/llama-server/mode.env").read_text(), re.M)
        return int(m.group(1)) if m else None
    except Exception:
        return None


async def llama_status():
    info = {"name": MODEL_NAME, "state": "offline", "slots": 0, "busy": 0, "ctx_used": None, "ctx_total": 0,
            "slot_states": []}
    headers = {"Authorization": f"Bearer {LLAMA_KEY}"} if LLAMA_KEY else {}
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            h = await c.get(f"{LLAMA_URL}/health", headers=headers)
            if h.status_code == 503:
                info["state"] = "loading"
                return info
            if h.status_code != 200:
                return info
            info["state"] = "ready"
            r = await c.get(f"{LLAMA_URL}/slots", headers=headers)
            if r.status_code == 200:
                slots = r.json()
                info["slots"] = len(slots)
                info["busy"] = sum(1 for s in slots if s.get("is_processing"))
                info["ctx_total"] = max((s.get("n_ctx") or 0 for s in slots), default=0)
                used = [slot_tokens(s) for s in slots]
                # --kv-unified: all slots share one pool of n_ctx tokens, so the sum is "in use"
                info["ctx_used"] = sum(u for u in used if u is not None) if any(u is not None for u in used) else None
                info["slot_states"] = ["busy" if s.get("is_processing") else "idle" for s in slots]
    except Exception:
        pass
    return info


# ---- llama-server slot mode (1 slot = full 131k context, 2 slots = Discord + dashboard together) ----
# Uses /usr/local/bin/llama-np (sudoers lets this user run only that script).
NP_MODE_FILE = Path("/etc/llama-server/mode.env")


@app.get("/api/llama/np")
def get_np(req: Request):
    require_key(req)
    try:
        m = re.search(r"^LLAMA_MODE=(\d)", NP_MODE_FILE.read_text(), re.M)
        return {"np": int(m.group(1)) if m else None, "installed": Path("/usr/local/bin/llama-np").exists()}
    except Exception:
        return {"np": None, "installed": Path("/usr/local/bin/llama-np").exists()}


@app.post("/api/llama/np/{n}")
def set_np(n: int, req: Request):
    require_key(req)
    if n not in (1, 2):
        raise HTTPException(status_code=400, detail="slots must be 1 or 2")
    if any(not j.done for j in JOBS.values()):
        raise HTTPException(status_code=409, detail="a reply is still running in the dashboard; wait for it or stop it")
    r = subprocess.run(["sudo", "-n", "/usr/local/bin/llama-np", str(n), "--no-wait"],
                       capture_output=True, text=True, timeout=30)
    msg = (r.stdout or r.stderr).strip()[:300]
    if r.returncode != 0:
        raise HTTPException(status_code=409, detail=msg or "switch failed")
    return {"ok": True, "message": msg}


@app.get("/api/debug/slots")
async def debug_slots(req: Request):
    # Field names of llama-server's /slots for this build (no prompt text), to fix "Context in use".
    require_key(req)
    headers = {"Authorization": f"Bearer {LLAMA_KEY}"} if LLAMA_KEY else {}
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.get(f"{LLAMA_URL}/slots", headers=headers)
    out = []
    for s in r.json() if r.status_code == 200 else []:
        row = {"fields": {k: v for k, v in s.items() if isinstance(v, (int, float, bool)) or v is None},
               "nested": {k: sorted(v.keys()) if isinstance(v, dict) else
                          (sorted(v[0].keys()) if v and isinstance(v[0], dict) else type(v).__name__)
                          for k, v in s.items() if isinstance(v, (dict, list))},
               "tokens_found": slot_tokens(s)}
        nt = s.get("next_token")
        if isinstance(nt, list) and nt and isinstance(nt[0], dict):
            row["next_token[0]"] = {k: v for k, v in nt[0].items() if not isinstance(v, (dict, list, str))}
        out.append(row)
    return {"status": r.status_code, "slots": out}


def package_power():
    try:
        energy = int((RAPL / "energy_uj").read_text())
        wrap = int((RAPL / "max_energy_range_uj").read_text())
    except Exception:
        return None
    now = time.monotonic()
    last_t, last_e = _rapl_last["t"], _rapl_last["e"]
    _rapl_last["t"], _rapl_last["e"] = now, energy
    if last_t is None or now <= last_t:
        return None
    used = energy - last_e
    if used < 0:
        used += wrap
    return round(used / 1e6 / (now - last_t), 1)


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        return ""


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def init_boot_state():
    # Work out how the previous run ended. Power and restart buttons write a reason first;
    # a "running" marker left behind from an earlier boot means the machine stopped without warning.
    st = load_state()
    bid = boot_id()
    if st.get("boot_id") == bid:
        prev = st.get("prev_stop", "Unknown")          # dashboard restarted within the same boot
    elif st.get("reason") in ("dashboard restart", "dashboard shutdown"):
        prev = st["reason"].capitalize()
    elif st.get("reason") == "running":
        prev = "Unexpected stop (power loss or crash)"
    else:
        prev = "Unknown"
    save_state({"boot_id": bid, "reason": "running", "prev_stop": prev})
    return prev


BOOT_PREV_STOP = init_boot_state()


def boot_info():
    return {
        "time": dt.datetime.fromtimestamp(psutil.boot_time()).strftime("%b %d, %H:%M"),
        "prev_stop": BOOT_PREV_STOP,
    }


ARCTIC_STATE = Path("/run/fanctl/state.json")


def arctic_state():
    try:
        return json.loads(ARCTIC_STATE.read_text())
    except Exception:
        return None


# ---- token usage (reads llama-server /metrics; needs llama-server started with --metrics) ----
# Counts every request that goes through llama-server, including Open WebUI, not just this page.
# llama-server's counters reset when it restarts, so a drop is treated as a fresh start.

TOKENS_FILE = CHAT_DIR.parent / "tokens.json"
TOKEN_POLL = 30          # seconds between /metrics reads
TOKEN_KEEP_DAYS = 400
_tok = {"last": None, "days": {}, "up": False, "tps": None,
        "spec": {"drafted": 0, "accepted": 0, "recent": None, "last": None}}
_TOK_METRICS = {"prompt": "llamacpp:prompt_tokens_total", "generated": "llamacpp:tokens_predicted_total"}


def _tok_load():
    try:
        d = json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
        _tok["last"], _tok["days"], _tok["tps"] = d.get("last"), d.get("days", {}), d.get("tps")
    except Exception:
        pass


def _tok_save():
    tmp = TOKENS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"last": _tok["last"], "days": _tok["days"], "tps": _tok["tps"]}), encoding="utf-8")
    tmp.replace(TOKENS_FILE)


async def _tok_scrape():
    headers = {"Authorization": f"Bearer {LLAMA_KEY}"} if LLAMA_KEY else {}
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.get(f"{LLAMA_URL}/metrics", headers=headers)
        r.raise_for_status()
    out = {}
    for k, name in _TOK_METRICS.items():
        m = re.search(r"^" + re.escape(name) + r"\s+([0-9.eE+-]+)", r.text, re.M)
        out[k] = int(float(m.group(1))) if m else 0
    # Total seconds spent generating, used to work out the speed of recent replies.
    m = re.search(r"^llamacpp:tokens_predicted_seconds_total\s+([0-9.eE+-]+)", r.text, re.M)
    # MTP / speculative decoding: drafted and accepted tokens since llama-server started.
    spec = {}
    for k, name in (("drafted", "llamacpp:spec_decode_num_draft_tokens_total"),
                    ("accepted", "llamacpp:spec_decode_num_accepted_tokens_total")):
        mm = re.search(r"^" + re.escape(name) + r"\s+([0-9.eE+-]+)", r.text, re.M)
        if mm:
            spec[k] = int(float(mm.group(1)))
    out["_spec"] = spec
    return out, (float(m.group(1)) if m else None)


async def _tok_loop():
    while True:
        try:
            cur, gen_secs = await _tok_scrape()
            spec = cur.pop("_spec", {})
            _tok["up"] = True
            if "drafted" in spec:
                sp = _tok["spec"]
                prev = sp.get("last")
                # acceptance over the latest poll that had drafting (counters reset on restart)
                if prev and spec["drafted"] > prev["drafted"]:
                    sp["recent"] = round(100 * (spec["accepted"] - prev["accepted"]) / (spec["drafted"] - prev["drafted"]))
                sp.update(drafted=spec["drafted"], accepted=spec["accepted"], last=spec)
            last = _tok["last"]
            # Generation speed over the latest poll that had output; kept until the next reply.
            if last and gen_secs is not None and last.get("gen_secs") is not None:
                dtok, dsec = cur["generated"] - last.get("generated", 0), gen_secs - last["gen_secs"]
                if dtok > 0 and dsec > 0:
                    _tok["tps"] = round(dtok / dsec, 1)
            if last is not None:
                day = _tok["days"].setdefault(dt.date.today().isoformat(), {"prompt": 0, "generated": 0})
                for k in _TOK_METRICS:
                    prev = last.get(k, 0)
                    day[k] += cur[k] - prev if cur[k] >= prev else cur[k]
            _tok["last"] = {**cur, "gen_secs": gen_secs}
            cutoff = (dt.date.today() - dt.timedelta(days=TOKEN_KEEP_DAYS)).isoformat()
            for d in [d for d in _tok["days"] if d < cutoff]:
                del _tok["days"][d]
            _tok_save()
        except Exception:
            _tok["up"] = False          # llama-server loading, down, or --metrics missing
        await asyncio.sleep(TOKEN_POLL)


def token_days(n: int):
    today = dt.date.today()
    rows = []
    for i in range(n - 1, -1, -1):
        d = (today - dt.timedelta(days=i)).isoformat()
        v = _tok["days"].get(d, {})
        rows.append({"date": d, "prompt": v.get("prompt", 0), "generated": v.get("generated", 0)})
    return rows


def token_summary():
    week = token_days(7)
    return {
        "up": _tok["up"],
        "tps": _tok["tps"],
        "today": week[-1],
        "week": sum(r["prompt"] + r["generated"] for r in week),
        "total": sum(v.get("prompt", 0) + v.get("generated", 0) for v in _tok["days"].values()),
        "spec": {k: v for k, v in _tok["spec"].items() if k != "last"},
    }


@app.on_event("startup")
async def _tok_start():
    _tok_load()
    asyncio.create_task(_tok_loop())


@app.get("/api/tokens/daily")
def tokens_daily(days: int = 30):
    # No key needed: token counts only, so the cluster page can chart them.
    days = max(1, min(365, days))
    body = {"model": MODEL_NAME, **token_summary(), "days": token_days(days), "updated": int(time.time())}
    return JSONResponse(body, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PATH.read_text(encoding="utf-8")


@app.get("/api/stats")
async def stats(req: Request):
    require_key(req)
    now = dt.datetime.now().astimezone()
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    du = psutil.disk_usage("/")
    freq = psutil.cpu_freq()
    try:
        plug = await asyncio.wait_for(plug_power(), 6)
    except asyncio.TimeoutError:
        plug = {"error": "plug timed out"}
    if not plug.get("error"):
        plug.update(tou_info(plug.get("today_kwh")))
    return {
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%A, %B %d, %Y"),
        "tz": now.tzname(),
        "cpu": {
            "percent": psutil.cpu_percent(None),
            "cores": psutil.cpu_percent(None, percpu=True),
            "temp": cpu_temp(),
            "freq": freq.current if freq else None,
            "load": list(os.getloadavg()),
            "package_w": package_power(),
        },
        "mem": {
            "used": vm.used, "total": vm.total, "percent": vm.percent,
            "swap_used": sw.used, "swap_total": sw.total,
        },
        "disk": {"used": du.used, "total": du.total, "percent": du.percent},
        "uptime": time.time() - psutil.boot_time(),
        "gpus": gpus(),
        "plug": plug,
        "fans": fan_speeds(),
        "services": service_states(),
        "model": {**(await llama_status()), "np_mode": get_np_mode()},
        "boot": boot_info(),
        "arctic": arctic_state(),
        "tokens": token_summary(),
    }


# ---- file attachments: PDFs and text-based files become plain text ----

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
            raise HTTPException(status_code=422, detail=f"{name} is a binary file. Export it as PDF or text first (for example a netlist, BOM CSV, or PDF print).")
        text = data.decode("utf-8", errors="replace")

    truncated = len(text) > MAX_TEXT
    return {"name": name, "text": text[:MAX_TEXT], "truncated": truncated, "pages": pages}


# ---- saved chats: one JSON file per conversation, project folders, and a trash folder ----
# Nothing is ever erased: "delete" moves the chat's JSON into CHAT_DIR/trash, where it can be restored;
# "archive" moves it into CHAT_DIR/archive, out of the list but still readable.

import secrets
import threading

TRASH_DIR = CHAT_DIR / "trash"
TRASH_DIR.mkdir(parents=True, exist_ok=True)
ARCHIVE_DIR = CHAT_DIR / "archive"           # archived chats: out of the list, still readable
ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
PROJECTS_FILE = CHAT_DIR.parent / "projects.json"
_files = threading.Lock()          # one writer at a time for chat and project files


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(p: Path, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def trash_path(cid: str) -> Path:
    chat_path(cid)                 # validates the id
    return TRASH_DIR / f"{cid}.json"


def archive_path(cid: str) -> Path:
    chat_path(cid)                 # validates the id
    return ARCHIVE_DIR / f"{cid}.json"


def move_chat(src: Path, dst: Path, stamp=None, clear=()):
    """Move a chat file between chats / archive / trash, keeping its JSON."""
    with _files:
        d = read_json(src)
        if d is None:
            raise HTTPException(status_code=404, detail="no such chat")
        if dst.exists():
            raise HTTPException(status_code=409, detail="a chat with this id already exists there")
        for k in clear:
            d.pop(k, None)
        if stamp:
            d[stamp] = time.time()
        if d.get("project") and d["project"] not in project_ids():
            d["project"] = None
        write_json(dst, d)
        src.unlink()
        return d


def update_chat(cid: str, fn, create=None):
    """Read-modify-write a chat file under the lock. fn(d) edits d in place."""
    p = chat_path(cid)
    with _files:
        d = read_json(p)
        if d is None:
            if create is None:
                raise HTTPException(status_code=404, detail="no such chat")
            d = create
        fn(d)
        d["updated"] = time.time()
        write_json(p, d)
        return d


def load_projects():
    return read_json(PROJECTS_FILE, []) or []


def project_ids():
    return {p["id"] for p in load_projects()}


def is_live(cid: str) -> bool:
    j = JOBS.get(cid)
    return bool(j and not j.done)


@app.get("/api/chats")
def list_chats(req: Request):
    require_key(req)
    items = []
    for p in CHAT_DIR.glob("*.json"):
        d = read_json(p)
        if not d or "id" not in d:
            continue
        items.append({"id": d["id"], "title": d.get("title", "New chat"), "updated": d.get("updated", 0),
                      "project": d.get("project"), "live": is_live(d["id"])})
    return sorted(items, key=lambda x: x["updated"], reverse=True)


@app.get("/api/chats/{cid}")
def get_chat(cid: str, req: Request):
    require_key(req)
    d = read_json(chat_path(cid))
    if d is None:
        raise HTTPException(status_code=404, detail="no such chat")
    d["live"] = is_live(cid)
    return d


@app.put("/api/chats/{cid}")
async def put_chat(cid: str, req: Request):
    # Only used to move chats saved in the browser (old page version) onto the server.
    require_key(req)
    if is_live(cid):
        raise HTTPException(status_code=409, detail="a reply is still being written to this chat")
    body = await req.json()
    messages = body.get("messages", [])
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="messages must be a list")

    def fill(d):
        d.update({"id": cid, "title": str(body.get("title") or d.get("title") or "New chat")[:80],
                  "messages": messages})
    d = update_chat(cid, fill, create={"id": cid, "created": time.time()})
    return {"ok": True, "updated": d["updated"]}


@app.patch("/api/chats/{cid}")
async def patch_chat(cid: str, req: Request):
    # Rename a chat and/or move it into a project folder (project null = no folder).
    require_key(req)
    body = await req.json()

    def edit(d):
        if "title" in body:
            t = str(body["title"] or "").strip()[:80]
            if t:
                d["title"] = t
        if "project" in body:
            pid = body["project"] or None
            if pid and pid not in project_ids():
                raise HTTPException(status_code=400, detail="no such project")
            d["project"] = pid
    d = update_chat(cid, edit)
    return {"ok": True, "title": d.get("title"), "project": d.get("project")}


@app.delete("/api/chats/{cid}")
def delete_chat(cid: str, req: Request):
    # Moves the chat to the trash folder; the JSON is kept.
    require_key(req)
    if is_live(cid):
        raise HTTPException(status_code=409, detail="stop the reply before moving this chat to the trash")
    src, dst = chat_path(cid), trash_path(cid)
    with _files:
        d = read_json(src)
        if d is None:
            raise HTTPException(status_code=404, detail="no such chat")
        d["deleted"] = time.time()
        write_json(dst, d)
        src.unlink()
    return {"ok": True}


@app.post("/api/chats/{cid}/archive")
def archive_chat(cid: str, req: Request):
    require_key(req)
    if is_live(cid):
        raise HTTPException(status_code=409, detail="stop the reply before archiving this chat")
    move_chat(chat_path(cid), archive_path(cid), stamp="archived")
    return {"ok": True}


@app.get("/api/archive")
def list_archive(req: Request):
    require_key(req)
    items = []
    for p in ARCHIVE_DIR.glob("*.json"):
        d = read_json(p)
        if d and "id" in d:
            items.append({"id": d["id"], "title": d.get("title", "New chat"), "archived": d.get("archived", 0),
                          "project": d.get("project")})
    return sorted(items, key=lambda x: x["archived"], reverse=True)


@app.get("/api/archive/{cid}")
def get_archived(cid: str, req: Request):
    # Read an archived chat without moving it back.
    require_key(req)
    d = read_json(archive_path(cid))
    if d is None:
        raise HTTPException(status_code=404, detail="not in the archive")
    d["archived"] = d.get("archived") or True
    return d


@app.post("/api/archive/{cid}/unarchive")
def unarchive_chat(cid: str, req: Request):
    require_key(req)
    move_chat(archive_path(cid), chat_path(cid), clear=("archived",))
    return {"ok": True}


@app.delete("/api/archive/{cid}")
def trash_archived(cid: str, req: Request):
    # Archived chat -> trash (still kept as JSON).
    require_key(req)
    move_chat(archive_path(cid), trash_path(cid), stamp="deleted", clear=("archived",))
    return {"ok": True}


@app.get("/api/trash")
def list_trash(req: Request):
    require_key(req)
    items = []
    for p in TRASH_DIR.glob("*.json"):
        d = read_json(p)
        if d and "id" in d:
            items.append({"id": d["id"], "title": d.get("title", "New chat"), "deleted": d.get("deleted", 0)})
    return sorted(items, key=lambda x: x["deleted"], reverse=True)


@app.post("/api/trash/{cid}/restore")
def restore_chat(cid: str, req: Request):
    require_key(req)
    move_chat(trash_path(cid), chat_path(cid), clear=("deleted",))
    return {"ok": True}


@app.get("/api/projects")
def get_projects(req: Request):
    require_key(req)
    return load_projects()


@app.post("/api/projects")
async def new_project(req: Request):
    require_key(req)
    name = str((await req.json()).get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=400, detail="project needs a name")
    with _files:
        ps = load_projects()
        p = {"id": "p" + secrets.token_hex(5), "name": name, "created": time.time()}
        ps.append(p)
        write_json(PROJECTS_FILE, ps)
    return p


@app.patch("/api/projects/{pid}")
async def rename_project(pid: str, req: Request):
    require_key(req)
    name = str((await req.json()).get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=400, detail="project needs a name")
    with _files:
        ps = load_projects()
        for p in ps:
            if p["id"] == pid:
                p["name"] = name
                write_json(PROJECTS_FILE, ps)
                return p
    raise HTTPException(status_code=404, detail="no such project")


@app.delete("/api/projects/{pid}")
def delete_project(pid: str, req: Request):
    # Removes the folder only; its chats move back to the main list.
    require_key(req)
    with _files:
        ps = load_projects()
        if not any(p["id"] == pid for p in ps):
            raise HTTPException(status_code=404, detail="no such project")
        write_json(PROJECTS_FILE, [p for p in ps if p["id"] != pid])
        for f in CHAT_DIR.glob("*.json"):
            d = read_json(f)
            if d and d.get("project") == pid:
                d["project"] = None
                write_json(f, d)
    return {"ok": True}




# ---- machine power (shutdown / restart) ----

POWER_CMDS = {"shutdown": "poweroff", "restart": "reboot"}


@app.post("/api/power/{action}")
def power(action: str, req: Request):
    require_key(req)
    if action not in POWER_CMDS:
        raise HTTPException(status_code=404, detail="unknown action")
    # Record the reason first, so the next boot can report it as the previous stop.
    save_state({**load_state(), "reason": "dashboard " + ("restart" if action == "restart" else "shutdown")})
    # Run after a short delay so this response reaches the browser first.
    subprocess.Popen(["sh", "-c", f"sleep 2; sudo -n /usr/bin/systemctl {POWER_CMDS[action]}"])
    return {"ok": True, "action": action}


# ---- motherboard fans (Max / Auto) ----

@app.post("/api/fans/{mode}")
def fan_mode(mode: str, req: Request):
    require_key(req)
    if mode not in ("max", "auto"):
        raise HTTPException(status_code=404, detail="unknown mode")
    r = subprocess.run(["sudo", "-n", "/usr/local/bin/llm-fans", mode],
                       capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=(r.stderr or "fan control failed").strip()[:200])
    return {"ok": True, "mode": mode}


# ---- ARCTIC case fans: name, auto or manual speed (runs /usr/local/bin/fanctl through sudo) ----

def run_fanctl(*args):
    r = subprocess.run(["sudo", "-n", "/usr/local/bin/fanctl", *args],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=(r.stderr or "fan command failed").strip()[:200])


@app.post("/api/arctic/{channel}")
async def arctic_set(channel: int, req: Request):
    require_key(req)
    if not 1 <= channel <= 10:
        raise HTTPException(status_code=404, detail="bad channel")
    body = await req.json()
    if "name" in body:
        name = re.sub(r"[^A-Za-z0-9 _.]", "", str(body["name"])).strip()[:32]
        run_fanctl("name", str(channel), name)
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


# ---- replies run on the server ----
# Each reply is a background task that reads llama-server's stream and writes the answer, the
# model's reasoning and any agent steps into the chat's JSON file as it goes. The page only
# watches it (GET /api/chats/{id}/live), so switching chats, scrolling, reloading or closing the
# tab never loses a reply; reopening the chat picks the stream back up.

from html.parser import HTMLParser

JOBS = {}                     # chat id -> Job (kept 10 minutes after it finishes)
JOB_KEEP = 600
SAVE_EVERY = 1.0              # seconds between writes of the partial reply


class Job:
    def __init__(self, cid: str, idx: int):
        self.cid, self.idx = cid, idx
        self.events = []
        self.msg = {"role": "assistant", "content": "", "reasoning": "", "steps": [], "pending": True}
        self.done = False
        self.finished = None
        self.wake = asyncio.Event()
        self.task = None
        self.stopping = False
        self.in_think = False
        self.think_t0 = None
        self.last_save = 0.0

    def push(self, ev: dict):
        ev["i"] = len(self.events)
        ev["t"] = round(time.time(), 3)
        self.events.append(ev)
        m, kind = self.msg, ev["type"]
        if kind == "reasoning":
            self.think_t0 = self.think_t0 or ev["t"]
            m["reasoning"] += ev["text"]
        elif kind == "content":
            if self.think_t0 and "think_secs" not in m:
                m["think_secs"] = round(ev["t"] - self.think_t0, 1)
            m["content"] += ev["text"]
        elif kind == "step":
            m["steps"].append(ev["text"])
        elif kind == "search":
            m["sources"], m["searchNote"] = ev.get("sources", []), ev.get("note")
        elif kind == "image":
            m.setdefault("images", []).append(ev["image"])
        elif kind == "timings":
            m["timings"] = ev["timings"]
        elif kind == "error":
            m["content"] += ("\n\n" if m["content"] else "") + "⚠ " + ev["message"]
        old, self.wake = self.wake, asyncio.Event()
        old.set()

    def push_text(self, text: str):
        # Models that put their reasoning inside <think>...</think> in the answer text.
        while text:
            if self.in_think:
                k = text.find("</think>")
                if k < 0:
                    self.push({"type": "reasoning", "text": text})
                    return
                if k:
                    self.push({"type": "reasoning", "text": text[:k]})
                self.in_think, text = False, text[k + 8:].lstrip("\n")
            elif not self.msg["content"].strip() and text.lstrip().startswith("<think>"):
                self.in_think, text = True, text.lstrip()[7:]
            else:
                self.push({"type": "content", "text": text})
                return

    def _save(self):
        msg = {k: v for k, v in self.msg.items() if v not in ("", [], None) or k == "content"}

        def put(d):
            msgs = d.get("messages", [])
            if self.idx < len(msgs):
                msgs[self.idx] = msg
        try:
            update_chat(self.cid, put)
        except Exception:
            pass                    # chat file gone; nothing to save into

    async def save(self, force=False):
        now = time.monotonic()
        if force or now - self.last_save >= SAVE_EVERY:
            self.last_save = now
            await asyncio.to_thread(self._save)


def llama_headers():
    return {"Authorization": f"Bearer {LLAMA_KEY}"} if LLAMA_KEY else {}


async def stream_llama(job: Job, body: dict):
    async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10)) as c:
        async with c.stream("POST", f"{LLAMA_URL}/v1/chat/completions", json=body, headers=llama_headers()) as r:
            if r.status_code != 200:
                txt = (await r.aread()).decode("utf-8", "replace")
                try:
                    txt = json.loads(txt)["error"]["message"]
                except Exception:
                    pass
                job.push({"type": "error", "message": f"llama-server {r.status_code}: {txt[:300]}"})
                return
            job.push({"type": "status", "text": "Processing prompt"})
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    j = json.loads(data)
                except ValueError:
                    continue
                if j.get("error"):
                    job.push({"type": "error", "message": str(j["error"].get("message", j["error"]))[:300]})
                if j.get("timings"):
                    job.push({"type": "timings", "timings": j["timings"]})
                for ch in j.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("reasoning_content"):
                        job.push({"type": "reasoning", "text": d["reasoning_content"]})
                    if d.get("content"):
                        job.push_text(d["content"])
                await job.save()


class _PageText(HTMLParser):
    # Collects the visible text of an HTML page, skipping scripts and styles.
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
    # Opens a result page and returns the first part of its visible text.
    async with httpx.AsyncClient(timeout=10, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (LLM dashboard)"}) as c:
        r = await c.get(url)
    if "html" not in r.headers.get("content-type", ""):
        return ""
    p = _PageText()
    p.feed(r.text)
    return " ".join(p.parts)[:limit]


async def web_search(query: str, count: int = 4):
    # Ask the local SearXNG instance (its JSON output format must be enabled).
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{SEARXNG_URL}/search", params={"q": query, "format": "json"})
        r.raise_for_status()
        results = r.json().get("results", [])[:count]
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "content": x.get("content", "")}
            for x in results]


def last_user_text(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if p.get("type") == "text")
            return c or ""
    return ""


async def add_web_context(job: Job, body: dict, question: str):
    job.push({"type": "status", "text": "Searching the web"})
    sources, note = [], None
    try:
        sources = await web_search(question[:300])
    except Exception as e:
        note = f"Web search failed: {str(e)[:120]}"
    if sources:
        job.push({"type": "status", "text": "Reading the top results"})
        # Open the top two result pages; fall back to the search snippet if a page fails.
        top = sources[:2]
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
    job.push({"type": "search", "note": note,
              "sources": [{k: v for k, v in s.items() if k != "page"} for s in sources]})
    body["messages"] = [{"role": "system", "content": system}] + body.get("messages", [])


async def needs_search(question: str) -> bool:
    # Kept for compatibility; pick_route() makes this decision now.
    return (await pick_route(question)) == "web"


async def run_job(job: Job, body: dict, question: str):
    stopped = False
    try:
        busy = await chat_extras.busy_text()
        if busy:                                   # llama.cpp is swapped out for an HQ image
            job.push({"type": "content", "text": busy})
            return
        job.push({"type": "status", "text": "Choosing how to answer"})
        try:
            # The end of the message is the user's own words; attached file text comes first.
            hint = ("(Your previous reply in this chat was a generated image.) "
                    if chat_extras.made_image(body.get("messages", [])) else "")
            route = await pick_route(hint + question[-1500:])
        except Exception:
            route = "none"
        if route == "design":
            async for ev in design_events(question):
                job.push(ev)
                await job.save()
        elif route == "image":
            async for ev in chat_extras.image_events(body.get("messages", []), question):
                job.push(ev)
                await job.save()
        else:
            if route == "web":
                await add_web_context(job, body, question)
                await job.save(force=True)
            chat_extras.add_diagram_guide(body)
            await stream_llama(job, body)
    except asyncio.CancelledError:
        stopped = True
    except Exception as e:
        job.push({"type": "error", "message": f"{type(e).__name__}: {str(e)[:300]}"})
    finally:
        job.msg["pending"] = False
        if stopped:
            job.msg["stopped"] = True
        job.stopping = True                        # ignore further Stop presses during the final save
        await asyncio.to_thread(job._save)        # saved before "done", so the page reloads the final copy
        job.done, job.finished = True, time.time()
        job.push({"type": "done", "stopped": stopped})


@app.post("/api/chats/{cid}/send")
async def send_message(cid: str, req: Request):
    """Add the user's message, start the reply in the background, return at once."""
    require_key(req)
    if is_live(cid):
        raise HTTPException(status_code=409, detail="this chat is still answering the last message")
    body = await req.json()
    api_messages = body.get("messages")
    u = body.get("user") or {}
    if not isinstance(api_messages, list) or not api_messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list")
    user_msg = {"role": "user", "content": str(u.get("content", "")),
                "files": [str(f) for f in (u.get("files") or [])][:50]}
    if u.get("ctx"):
        user_msg["ctx"] = str(u["ctx"])
    project = body.get("project") or None
    if project and project not in project_ids():
        project = None

    def add(d):
        if not d.get("messages"):
            d["title"] = str(body.get("title") or d.get("title") or "New chat")[:80]
        d.setdefault("project", project)
        msgs = d.setdefault("messages", [])
        if msgs and msgs[-1].get("pending"):          # left over from a crash
            msgs[-1]["pending"] = False
        msgs += [user_msg, {"role": "assistant", "content": "", "pending": True}]
    d = await asyncio.to_thread(update_chat, cid, add, {"id": cid, "created": time.time(), "messages": []})

    job = Job(cid, len(d["messages"]) - 1)
    JOBS[cid] = job
    llama_body = {"messages": api_messages, "stream": True}
    for k in ("temperature", "top_p", "top_k", "min_p", "max_tokens", "chat_template_kwargs"):
        if k in body:
            llama_body[k] = body[k]
    job.task = asyncio.create_task(run_job(job, llama_body, last_user_text(api_messages)))
    return {"ok": True, "index": job.idx}


@app.get("/api/chats/{cid}/live")
async def live_stream(cid: str, req: Request, after: int = 0):
    """Server-sent events for the chat's current reply, replayed from event number `after`."""
    require_key(req)
    chat_path(cid)
    job = JOBS.get(cid)
    if job is None:
        return Response(status_code=204)          # nothing running: the chat file is up to date

    async def gen():
        i = max(0, after)
        while True:
            wake = job.wake                       # take it before checking, so no event is missed
            while i < len(job.events):
                yield f"data: {json.dumps(job.events[i], ensure_ascii=False)}\n\n".encode()
                i += 1
            if job.done:
                return
            try:
                await asyncio.wait_for(wake.wait(), 15)
            except asyncio.TimeoutError:
                yield b": keepalive\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/chats/{cid}/stop")
def stop_reply(cid: str, req: Request):
    require_key(req)
    job = JOBS.get(cid)
    if job and not job.done and not job.stopping and job.task:
        job.stopping = True
        job.task.cancel()
    return {"ok": True}


async def _jobs_cleanup():
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for cid in [c for c, j in JOBS.items() if j.done and now - (j.finished or now) > JOB_KEEP]:
            JOBS.pop(cid, None)


def _recover_interrupted():
    # A reply that was being written when the dashboard stopped: keep what arrived, mark it.
    for f in CHAT_DIR.glob("*.json"):
        d = read_json(f)
        msgs = (d or {}).get("messages") or []
        if msgs and msgs[-1].get("pending"):
            msgs[-1]["pending"] = False
            msgs[-1]["content"] = (msgs[-1].get("content") or "") + \
                ("\n\n" if msgs[-1].get("content") else "") + "⚠ Interrupted: the dashboard restarted during this reply."
            write_json(f, d)


@app.on_event("startup")
async def _jobs_start():
    await asyncio.to_thread(_recover_interrupted)
    asyncio.create_task(_jobs_cleanup())


# ---- route choice and the KiCad design agent ----

KICAD_DIR = Path(os.environ.get("KICAD_AGENT_DIR", str(Path.home() / "kicad-agent")))
MAX_IDEA = 100_000                 # characters; the idea is passed to run.py as an argument
_design_lock = asyncio.Lock()      # one design at a time, so runs don't share the model
STEP_RE = re.compile(r"\[round\] (\S+) -> (.*)")


async def pick_route(question: str) -> str:
    # One quick call: does this message need the design agent, the web, or neither?
    if not question.strip():
        return "none"
    body = {
        "messages": [{"role": "user", "content": (
            "Classify the message below. Reply with only one word.\n"
            "DESIGN: it asks to design, create or build a new circuit, board, schematic or KiCad project, "
            "or to make, build or update the PCB for a saved design. "
            "Asking to draw, sketch, show, explain or illustrate a circuit, schematic or block diagram "
            "in the chat is NOT DESIGN, unless it asks for KiCad files, a KiCad project or a PCB.\n"
            "WEB: it needs current information from the internet, such as today's weather, news, prices, "
            "schedules or recent events.\n"
            "IMAGE: it asks you to draw, generate, paint, render or show a picture, photo, illustration, logo, "
            "icon, wallpaper or artwork, or to change or redo an image you generated earlier. "
            "Diagrams, flowcharts, charts and graphs are NOT images.\n"
            "NO: anything else, including questions about parts, explanations, reviews, and requests for "
            "diagrams, flowcharts, block diagrams, charts or graphs (you draw those yourself).\n\n"
            "Message: " + question)}],
        "max_tokens": 4,
        "temperature": 0,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(f"{LLAMA_URL}/v1/chat/completions", json=body, headers=llama_headers())
        r.raise_for_status()
    word = (r.json()["choices"][0]["message"]["content"] or "").strip().upper()
    if word.startswith("DESIGN"):
        return "design"
    if word.startswith("WEB"):
        return "web"
    if word.startswith("IMAGE"):
        return "image"
    return "none"


def kicad_python():
    venv = KICAD_DIR / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else "python3"


async def design_events(idea: str):
    """Runs the KiCad agent and yields its steps, then its answer, as job events."""
    if not (KICAD_DIR / "run.py").exists():
        yield {"type": "content", "text": f"The KiCad agent was not found at {KICAD_DIR}."}
        return
    if len(idea) > MAX_IDEA:
        yield {"type": "content", "text": "The description and attachments are too long for the KiCad agent."}
        return
    if _design_lock.locked():
        yield {"type": "content", "text": "A KiCad design is already running. Wait for it to finish, then send this again."}
        return
    async with _design_lock:
        env = {**os.environ, "LLAMA_URL": LLAMA_URL, "LLAMA_API_KEY": LLAMA_KEY, "PYTHONUNBUFFERED": "1"}
        proc = await asyncio.create_subprocess_exec(
            kicad_python(), "-u", "run.py", idea, cwd=str(KICAD_DIR), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out_task = asyncio.create_task(proc.stdout.read())
        other = []                     # stderr lines that aren't steps, kept for error reports
        try:
            yield {"type": "step", "text": "KiCad agent started"}
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip()
                m = STEP_RE.match(line)
                if m:
                    yield {"type": "step", "text": f"{m.group(1)}: {m.group(2)[:200]}"}
                elif line:
                    other.append(line)
                    if line.startswith("[warn]"):
                        yield {"type": "step", "text": line}
            await proc.wait()
            answer = (await out_task).decode("utf-8", "replace").strip()
            if proc.returncode != 0:
                tail = "\n".join(other[-25:])
                answer = (answer + "\n\n" if answer else "") + \
                    f"The agent stopped with an error (exit {proc.returncode}):\n```\n{tail}\n```"
            yield {"type": "content", "text": answer or "The agent finished without an answer."}
        finally:
            if proc.returncode is None:    # Stop pressed: end the agent too
                proc.kill()
                await proc.wait()
            out_task.cancel()

# >>> model-switch v4 >>>
# Lists /etc/llm-models/*.service and switches llama-server between them through the
# llm-switch root helper (sudo rule in /etc/sudoers.d/llm-model). Added by dashswitch_v4.
import os as _ms_os
import re as _ms_re
import subprocess as _ms_sub
from pathlib import Path as _MsPath

LLM_MODELS_DIR = _MsPath(_ms_os.environ.get("LLM_MODELS_DIR", "/etc/llm-models"))
LLM_SWITCH = _ms_os.environ.get("LLM_SWITCH", "/usr/local/sbin/llm-switch")
LLAMA_UNIT = _MsPath(_ms_os.environ.get("LLAMA_UNIT", "/etc/systemd/system/llama-server.service"))
_MS_NAME = _ms_re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


def _ms_label(text):
    m = _ms_re.search(r"(?:^|\s)(?:-m|--model)\s+(\S+)", text)
    if not m:
        return None
    stem = _MsPath(m.group(1)).name
    stem = _ms_re.sub(r"(-\d{5}-of-\d{5})?\.gguf$", "", stem)
    return stem


def _ms_models():
    out = []
    for f in sorted(LLM_MODELS_DIR.glob("*.service")):
        name = f.stem
        if not _MS_NAME.match(name):
            continue
        try:
            label = _ms_label(f.read_text()) or name
        except OSError:
            continue
        out.append({"name": name, "label": label, "path": f})
    return out


def _ms_current(models):
    try:
        live = LLAMA_UNIT.read_bytes()
    except OSError:
        return None, None
    try:
        live_label = _ms_label(live.decode(errors="replace"))
    except Exception:
        live_label = None
    for m in models:
        try:
            if m["path"].read_bytes() == live:
                return m["name"], live_label
        except OSError:
            pass
    return None, live_label


def _ms_sync_name(label):
    global MODEL_NAME
    if label:
        MODEL_NAME = label


@app.get("/api/models")
async def ms_list_models(req: Request):
    require_key(req)
    models = _ms_models()
    current, label = _ms_current(models)
    _ms_sync_name(label)
    try:
        state = (await llama_status()).get("state", "unknown")
    except Exception:
        state = "unknown"
    return {"models": [{"name": m["name"], "label": m["label"]} for m in models],
            "current": current, "label": label, "state": state}


@app.post("/api/models/{name}")
def ms_switch_model(name: str, req: Request):
    require_key(req)
    if not _MS_NAME.match(name) or name not in {m["name"] for m in _ms_models()}:
        raise HTTPException(status_code=404, detail="unknown model")
    try:
        _mstok_poll()          # credit the outgoing model's last tokens before its counters reset
    except Exception:
        pass
    r = _ms_sub.run(["sudo", "-n", LLM_SWITCH, name], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=(r.stderr or r.stdout or "switch failed").strip()[:300])
    _ms_sync_name(_ms_current(_ms_models())[1])
    return {"ok": True, "model": name}


try:
    _ms_sync_name(_ms_current(_ms_models())[1])
except Exception:
    pass
# ---- tokens per model: reads llama-server /metrics and credits each reading to the running model ----
import datetime as _ms_dt
import json as _ms_json
import threading as _ms_thr
import time as _ms_time
import urllib.request as _ms_url

_MSTOK_FILE = _MsPath(_ms_os.environ.get("TOKENS_BY_MODEL", str(_MsPath(__file__).with_name("tokens_by_model.json"))))
_MSTOK_LOCK = _ms_thr.Lock()
_MSTOK_KEEP_DAYS = 400


def _mstok_load():
    try:
        return _ms_json.loads(_MSTOK_FILE.read_text())
    except Exception:
        return {"days": {}, "last": None, "speed": {}}


def _mstok_metrics():
    req = _ms_url.Request(f"{LLAMA_URL}/metrics")
    if LLAMA_KEY:
        req.add_header("Authorization", f"Bearer {LLAMA_KEY}")
    with _ms_url.urlopen(req, timeout=3) as r:
        text = r.read().decode(errors="replace")
    vals = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            name = parts[0].split("{")[0].split(":")[-1]
            try:
                vals[name] = float(parts[1])
            except ValueError:
                pass
    return {"prompt": vals.get("prompt_tokens_total"), "gen": vals.get("tokens_predicted_total"),
            "secs": vals.get("tokens_predicted_seconds_total", 0.0)}


def _mstok_poll():
    with _MSTOK_LOCK:
        m = _mstok_metrics()
        if m["prompt"] is None or m["gen"] is None:
            return
        _, label = _ms_current(_ms_models())
        label = label or MODEL_NAME or "unknown"
        d = _mstok_load()
        last = d.get("last")
        if last and m["gen"] >= last["gen"] and m["prompt"] >= last["prompt"]:
            dg, dp, ds = m["gen"] - last["gen"], m["prompt"] - last["prompt"], m["secs"] - last.get("secs", 0)
        else:                      # first reading, or llama-server restarted and its counters reset
            dg, dp, ds = (m["gen"], m["prompt"], m["secs"]) if last else (0, 0, 0)
        day = _ms_dt.datetime.now().astimezone().strftime("%Y-%m-%d")
        if dg or dp:
            e = d["days"].setdefault(day, {}).setdefault(label, {"gen": 0, "prompt": 0})
            e["gen"] += int(dg); e["prompt"] += int(dp)
            if dg > 0 and ds > 0:
                d.setdefault("speed", {})[label] = round(dg / ds, 1)
        d["last"] = {**m, "model": label}
        for old in sorted(d["days"])[:-_MSTOK_KEEP_DAYS]:
            del d["days"][old]
        tmp = _MSTOK_FILE.with_suffix(".tmp")
        tmp.write_text(_ms_json.dumps(d))
        tmp.replace(_MSTOK_FILE)


def _mstok_loop():
    while True:
        try:
            _mstok_poll()
        except Exception:
            pass
        _ms_time.sleep(10)


if not getattr(_ms_os, "_mstok_thread_started", False):
    _ms_os._mstok_thread_started = True
    _ms_thr.Thread(target=_mstok_loop, daemon=True, name="tokens-by-model").start()


@app.get("/api/tokens/models")
def ms_tokens_by_model(req: Request):
    require_key(req)
    d = _mstok_load()
    today = _ms_dt.date.today()
    week = {(today - _ms_dt.timedelta(days=i)).isoformat() for i in range(7)}
    out = {}
    for day, models in d.get("days", {}).items():
        for label, v in models.items():
            o = out.setdefault(label, {"label": label, "today": {"gen": 0, "prompt": 0},
                                       "week": {"gen": 0, "prompt": 0}, "all": {"gen": 0, "prompt": 0}})
            for span, on in (("today", day == today.isoformat()), ("week", day in week), ("all", True)):
                if on:
                    o[span]["gen"] += v["gen"]; o[span]["prompt"] += v["prompt"]
    for label, o in out.items():
        o["speed"] = d.get("speed", {}).get(label)
    _, current = _ms_current(_ms_models())
    rows = sorted(out.values(), key=lambda o: (o["label"] != current, -o["all"]["gen"] - o["all"]["prompt"]))
    return {"current": current, "since": min(d.get("days", {}) or [None]), "models": rows}

# <<< model-switch v4 <<<

# >>> chat-extras v1 >>>
# Diagrams (mermaid/svg rendered by the page) and model-decided images. See chat_extras.py.
import sys as _cx_sys
_cx_sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_extras
chat_extras.setup(globals())
# <<< chat-extras v1 <<<

# >>> agent-tab v1 >>>
# Agent tab: proxy to the local OpenCode server (opencode-agent.service). See agent_tab.py.
import sys as _ag_sys
_ag_sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_tab
agent_tab.setup(globals())
# <<< agent-tab v1 <<<

# >>> file-reader v1 >>>
# Zip and document attachments: unpacked in memory and returned as text. See file_reader.py.
import sys as _fr_sys
_fr_sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_reader
file_reader.setup(globals())
# <<< file-reader v1 <<<

# >>> context-fit v1 >>>
# Measure each request with llama-server's tokenizer and trim it to fit. See context_fit.py.
import sys as _u_sys
_u_sys.path.insert(0, str(Path(__file__).resolve().parent))
import context_fit
context_fit.setup(globals())
# <<< context-fit v1 <<<

# >>> github v1 >>>
# GitHub: the chat reads your repos (read-only) and a GitHub panel connects gh. See github_tools.py.
import sys as _gh_sys
_gh_sys.path.insert(0, str(Path(__file__).resolve().parent))
import github_tools
github_tools.setup(globals())
# <<< github v1 <<<
