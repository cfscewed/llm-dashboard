"""Diagrams and images inside the 8080 chat (dash_diagrams v9).

The model decides:
  * Diagrams: every normal reply gets a short system note saying it may answer with a
    ```mermaid or ```svg block; the page renders those inline (static/chat_extras.js).
  * Images: pick_route() has an IMAGE choice next to DESIGN and WEB. The model writes the
    Stable Diffusion prompt, the iGPU draws a preview into the reply (gpu-swap /preview), and
    each image gets a ⭐ HQ button (SDXL on the P100s via gpu-swap /hq).

app.py calls setup(globals()) once, then uses the functions below from run_job().

Settings (environment, e.g. the llm-dashboard.service drop-in):
  SWAP_URL       default http://127.0.0.1:1234
  SWAP_API_KEY   gpu-swap key (images are off without it)
  IMAGINE_DIR    default ~/llm-dashboard/images
  DIAGRAMS       set to 0 to stop telling the model about diagrams
  PRESENCE_PENALTY  default 0 (off)
  DIAGRAM_FIX    set to 0 to stop the page asking the model to repair diagrams that fail to draw
"""
import asyncio
import base64
import json
import os
import random
import re
import time
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
STATIC_FILES = {"mermaid.min.js": "text/javascript", "chat_extras.js": "text/javascript",
                "chat_extras.css": "text/css"}
SWAP_URL = os.environ.get("SWAP_URL", "http://127.0.0.1:1234").rstrip("/")
SWAP_KEY = os.environ.get("SWAP_API_KEY", "")
IMG_DIR = Path(os.environ.get("IMAGINE_DIR", str(HERE / "images")))
DIAGRAMS_ON = os.environ.get("DIAGRAMS", "1") != "0"
# Off by default since v8: at 1.0 it pushed Qwen away from tokens it had already used, such as the
# closing ``` and line breaks, so explanations got glued onto diagram code. Set e.g. 0.5 to try it again.
PRESENCE_PENALTY = float(os.environ.get("PRESENCE_PENALTY", "0"))
DIAGRAM_FIX_ON = os.environ.get("DIAGRAM_FIX", "1") != "0"
MAX_DIAGRAM = 20_000            # characters of diagram code accepted for a repair

PREVIEW_SIZE = {"square": (512, 512), "portrait": (448, 640), "landscape": (640, 448)}
HQ_SIZE = {"square": (1024, 1024), "portrait": (832, 1216), "landscape": (1216, 832)}
DEFAULT_NEG = "lowres, blurry, jpeg artifacts, watermark, text, deformed, extra fingers"
IMG_MARK = "[Generated image"
NAME_RE = re.compile(r"[\w.-]+\.png")

DIAGRAM_GUIDE = """\
This chat renders diagrams inline. Decide for yourself when a picture explains better than text.
- When the user asks for a diagram, chart, flowchart or visual, or when a process, flow, sequence, \
state machine, hierarchy, timeline, schedule, architecture, signal path or comparison would be \
clearer drawn, include it as a fenced ```mermaid code block (Mermaid 11 syntax: flowchart, \
sequenceDiagram, stateDiagram-v2, classDiagram, erDiagram, gantt, timeline, mindmap, pie, \
xychart-beta, block-beta). Briefly explain it in text as well.
- In Mermaid, put any label with spaces or punctuation in double quotes, e.g. A["5 V rail (LDO)"] --> B["MCU"]. \
Use simple node ids (A, B, mcu1), never the word end as an id, and no HTML or Markdown inside labels.
- For things Mermaid cannot draw (circuit symbols, board outlines, custom illustrations, icons, \
precise layouts), use a fenced ```svg block holding one complete <svg xmlns="http://www.w3.org/2000/svg" \
viewBox="..."> element with readable text, no scripts and no external links or images.
- Keep each diagram focused: one per code block, usually under 25 nodes.
- Put each ``` fence on its own line, and leave a blank line after the closing ``` before any more text. \
Never continue your explanation inside the code block.
- Do not add a diagram to short factual answers, casual chat, or when the user only wants text or code.
- Plan a diagram in a few short lines of thought, then write its code once, in the answer. Do not draft, \
check or rewrite diagram code or coordinates in your reasoning, and do not reconsider the same layout twice.
- Prefer Mermaid. Use SVG only when Mermaid can't show it, and keep an SVG simple: under about 40 elements.
- If you don't know the user's specific setup, draw a typical one, say so in one sentence, and ask what differs.
- You cannot see the rendered result. If the user says a diagram failed to render, rewrite it with simpler syntax."""

D = {}            # app.py's globals: LLAMA_URL, LLAMA_KEY, require_key, update_chat, chat_path


def setup(app_globals):
    D.update(app_globals)
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    app = app_globals["app"]
    app.add_api_route("/static/{name}", static_file, methods=["GET"])
    app.add_api_route("/api/imagine/status", imagine_status, methods=["GET"])
    app.add_api_route("/api/imagine/img/{name}", imagine_img, methods=["GET"])
    app.add_api_route("/api/chats/{cid}/hq", chat_hq, methods=["POST"])
    app.add_api_route("/api/chats/{cid}/diagram-fix", diagram_fix, methods=["POST"])


# ---- static files for the page ----

async def static_file(name: str):
    if name not in STATIC_FILES or not (STATIC_DIR / name).is_file():
        raise HTTPException(404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name],
                        headers={"Cache-Control": "no-cache"})


# ---- diagrams ----

def add_diagram_guide(body: dict):
    """Adds the diagram note to the system message (one system message, first, as Qwen expects)."""
    if PRESENCE_PENALTY and "presence_penalty" not in body:
        body["presence_penalty"] = PRESENCE_PENALTY
    if not DIAGRAMS_ON:
        return
    msgs = body.setdefault("messages", [])
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        msgs[0] = {**msgs[0], "content": msgs[0]["content"].rstrip() + "\n\n" + DIAGRAM_GUIDE}
    else:
        msgs.insert(0, {"role": "system", "content": DIAGRAM_GUIDE})


def fnv1a(text: str) -> str:
    """Same 32-bit hash as the page's fnv1a(), over UTF-16 code units, to key repaired diagrams."""
    h = 0x811C9DC5
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        h ^= data[i] | (data[i + 1] << 8)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


FIX_PROMPT = """The {what} below failed to render. Error from the renderer:
{error}

Rewrite it so it renders correctly, keeping the same content and meaning. Rules:
{rules}
Reply with only the corrected code inside one ```{lang} fenced block, and nothing after it.

Broken code:
{code}"""
FIX_RULES = {
    "mermaid": "- Valid Mermaid 11 syntax. Keep the same diagram type.\n"
               "- One statement per line. Put every label with spaces or punctuation in double quotes, "
               "e.g. A[\"Power (5 V)\"]. No double quotes, HTML or Markdown inside labels.\n"
               "- Simple node ids (A, B, mcu1); never use end as an id.\n"
               "- Remove any explanation text that ended up inside the code.",
    "svg": "- One complete, well-formed <svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"...\"> element.\n"
           "- Escape & as &amp; and < as &lt; in text. No HTML entities such as &nbsp; or &mdash;.\n"
           "- No scripts, external links or images. Remove any explanation text that ended up inside the code.",
}


async def diagram_fix(cid: str, req: Request):
    """Body: {mi, kind, code, error}. Asks the model (no thinking) to repair a diagram that failed to draw,
    and saves the result under the message's "dfix" map, keyed by the hash of the broken code."""
    D["require_key"](req)
    D["chat_path"](cid)
    if not DIAGRAM_FIX_ON:
        raise HTTPException(404, "diagram repair is turned off (DIAGRAM_FIX=0)")
    b = await req.json()
    kind, code, error = str(b.get("kind", "")), str(b.get("code", "")), str(b.get("error", ""))[:600]
    mi = int(b.get("mi", -1))
    if kind not in FIX_RULES or not code.strip() or len(code) > MAX_DIAGRAM:
        raise HTTPException(400, "nothing to repair")
    busy = await busy_text()
    if busy:
        raise HTTPException(503, busy)
    body = {
        "messages": [{"role": "user", "content": FIX_PROMPT.format(
            what="Mermaid diagram" if kind == "mermaid" else "SVG drawing", error=error or "unknown",
            rules=FIX_RULES[kind], lang=kind, code=code)}],
        "max_tokens": 4000,
        "temperature": 0.2,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    key = D.get("LLAMA_KEY")
    try:
        async with httpx.AsyncClient(timeout=180) as c:
            r = await c.post(f"{D['LLAMA_URL']}/v1/chat/completions", json=body,
                             headers={"Authorization": f"Bearer {key}"} if key else {})
            r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"] or ""
    except Exception as e:
        raise HTTPException(502, f"the model couldn't be reached: {str(e)[:160]}")
    m = re.search(r"```[ \t]*(?:mermaid|mmd|svg|xml|html)?[ \t]*\n(.*?)(?:\n[ \t]*```|$)", text, re.S)
    fixed = (m.group(1) if m else text).strip()
    if kind == "svg":
        a, z = fixed.find("<svg"), fixed.rfind("</svg>")
        if a < 0:
            raise HTTPException(502, "the model's answer had no SVG")
        fixed = fixed[a:z + 6] if z > a else fixed[a:]
    if not fixed or fixed == code.strip():
        raise HTTPException(502, "the model returned the same code")
    k = fnv1a(kind + "\u0000" + code)

    def put(d):
        msgs = d.get("messages") or []
        if 0 <= mi < len(msgs) and msgs[mi].get("role") == "assistant" and not msgs[mi].get("pending"):
            msgs[mi].setdefault("dfix", {})[k] = fixed
    try:
        await asyncio.to_thread(D["update_chat"], cid, put)
    except HTTPException:
        pass                           # chat gone or archived: still return the repair
    return {"key": k, "code": fixed}


# ---- gpu-swap ----

BUSY_TEXT = {
    "switching": "🎨 The GPUs are switching over to render an HQ image. Chat is back in about a minute.",
    "image": "🎨 Busy rendering an HQ image on the GPUs. Chat is back about a minute after it finishes.",
    "loading": "🎨 An HQ image just finished and the chat model is reloading. Try again in about 30 seconds.",
}


async def swap_mode():
    """gpu-swap mode: llm / switching / image / loading, or 'offline' if it can't be reached."""
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            return (await c.get(SWAP_URL + "/status")).json().get("mode", "llm")
    except Exception:
        return "offline"


async def busy_text():
    """A 'busy rendering' reply while llama.cpp is swapped out for SDXL, else None."""
    return BUSY_TEXT.get(await swap_mode())


async def imagine_status():
    return {"mode": await swap_mode(), "images": bool(SWAP_KEY)}


async def _swap(path, payload, timeout):
    if not SWAP_KEY:
        raise RuntimeError("image generation is off: SWAP_API_KEY isn't set for the dashboard")
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(SWAP_URL + path, json=payload, headers={"Authorization": f"Bearer {SWAP_KEY}"})
    if r.status_code != 200:
        raise RuntimeError(f"gpu-swap {r.status_code}: {r.text[:200]}")
    data = r.json()
    if not data.get("images"):
        raise RuntimeError("gpu-swap returned no image")
    seed = payload.get("seed")
    try:
        seed = json.loads(data.get("info", "{}"))["all_seeds"][0]
    except Exception:
        pass
    return data["images"][0], seed


def _save(b64, meta):
    name = time.strftime("%Y%m%d-%H%M%S") + f"-{meta['kind']}-{meta['seed']}.png"
    (IMG_DIR / name).write_bytes(base64.b64decode(b64))
    (IMG_DIR / (name + ".json")).write_text(json.dumps(meta))
    return name


async def imagine_img(name: str):
    if not NAME_RE.fullmatch(name) or not (IMG_DIR / name).is_file():
        raise HTTPException(404)
    return FileResponse(IMG_DIR / name, media_type="image/png")


# ---- images in a reply ----

def _text(m, limit=1500):
    c = m.get("content")
    if isinstance(c, list):
        c = " ".join(p.get("text", "") for p in c if p.get("type") == "text")
    return (c or "")[-limit:]


def made_image(messages):
    """True when the last reply in the chat was an image, so 'make it blue' counts as an image ask."""
    for m in reversed(messages):
        if m.get("role") == "assistant":
            return IMG_MARK in _text(m, 100_000)
    return False


async def plan_image(messages):
    """The model turns the conversation into a Stable Diffusion prompt plus a one-line reply."""
    convo = "\n".join(f"{m.get('role', 'user').upper()}: {_text(m)}"
                      for m in messages[-6:] if m.get("role") in ("user", "assistant"))
    body = {
        "messages": [{"role": "user", "content": (
            "You write prompts for a Stable Diffusion image model. Read the conversation and work out the image "
            "the user wants now. If they are changing an image generated earlier (shown as [Generated image: ...]), "
            "start from that prompt and apply the change.\n"
            "Reply with only JSON, no other text:\n"
            '{"prompt": "...", "negative": "...", "shape": "square|portrait|landscape", "reply": "..."}\n'
            "prompt: English, comma-separated visual description under 60 words: subject first, then setting, "
            "style, lighting, then quality words like 'detailed, sharp focus'.\n"
            "negative: things to keep out of the image, or an empty string.\n"
            "shape: portrait for people and tall subjects, landscape for scenes, otherwise square.\n"
            "reply: one short, friendly sentence telling the user what you're drawing.\n\n"
            "Conversation:\n" + convo)}],
        "max_tokens": 300,
        "temperature": 0.3,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    key = D.get("LLAMA_KEY")
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post(f"{D['LLAMA_URL']}/v1/chat/completions", json=body,
                         headers={"Authorization": f"Bearer {key}"} if key else {})
        r.raise_for_status()
    text = r.json()["choices"][0]["message"]["content"] or ""
    m = re.search(r"\{.*\}", text, re.S)
    plan = json.loads(m.group(0)) if m else {}
    if not str(plan.get("prompt", "")).strip():
        raise ValueError("no prompt in the model's answer")
    return plan


async def make_preview(prompt, negative=None, shape="square"):
    """SD-Turbo preview on the iGPU. Returns the saved image's metadata."""
    prompt = str(prompt).strip()[:1000]
    shape = shape if shape in PREVIEW_SIZE else "square"
    neg = str(negative or DEFAULT_NEG)[:1000]
    seed = random.randint(0, 2**31 - 1)
    w, h = PREVIEW_SIZE[shape]
    t0 = time.monotonic()
    b64, seed = await _swap("/preview/sdapi/v1/txt2img", {
        "prompt": prompt, "negative_prompt": neg, "width": w, "height": h,
        "steps": 2, "cfg_scale": 1.0, "seed": seed, "batch_size": 1}, 600)
    meta = {"kind": "preview", "prompt": prompt, "negative": neg, "shape": shape,
            "seed": seed, "w": w, "h": h, "secs": round(time.monotonic() - t0, 1)}
    meta["name"] = await asyncio.to_thread(_save, b64, meta)
    return meta


async def image_events(messages, question):
    """Job events for an IMAGE reply: a one-line answer, then the preview image."""
    if not SWAP_KEY:
        yield {"type": "content", "text": "I'd draw that, but image generation isn't set up for the dashboard "
                                          "(SWAP_API_KEY is missing from its environment)."}
        return
    yield {"type": "status", "text": "Writing the image prompt"}
    try:
        plan = await plan_image(messages)
    except Exception:
        plan = {"prompt": question[-400:], "reply": "Here's a first try."}
    if plan.get("reply"):
        yield {"type": "content", "text": str(plan["reply"])}
    yield {"type": "status", "text": "Drawing preview on the iGPU"}
    try:
        meta = await make_preview(plan["prompt"], plan.get("negative") or None, plan.get("shape") or "square")
    except Exception as e:
        yield {"type": "error", "message": f"The image failed: {str(e)[:200]}"}
        return
    yield {"type": "image", "image": meta}


# ---- ⭐ HQ for an image in a saved chat ----

async def chat_hq(cid: str, req: Request):
    """Body: {mi, gi, init_image}. Renders SDXL img2img on the P100s and adds it after the preview."""
    D["require_key"](req)
    D["chat_path"](cid)
    b = await req.json()
    mi, gi = int(b.get("mi", -1)), int(b.get("gi", -1))
    d = await asyncio.to_thread(D["read_json"], D["chat_path"](cid), {}) or {}
    msgs = d.get("messages") or []
    imgs = (msgs[mi].get("images") or []) if 0 <= mi < len(msgs) else []
    g = dict(imgs[gi]) if 0 <= gi < len(imgs) else None
    if not g or g.get("kind") != "preview":
        raise HTTPException(404, "image not found in this chat")
    init = re.sub(r"^data:image/\w+;base64,", "", str(b.get("init_image", "")))
    if not init:
        raise HTTPException(400, "init_image missing")
    shape = g.get("shape") if g.get("shape") in HQ_SIZE else "square"
    w, h = HQ_SIZE[shape]
    t0 = time.monotonic()
    try:
        b64, seed = await _swap("/hq/sdapi/v1/img2img", {
            "prompt": g["prompt"], "negative_prompt": g.get("negative") or DEFAULT_NEG, "init_images": [init],
            "denoising_strength": 0.55, "width": w, "height": h, "steps": 30, "cfg_scale": 6.0,
            "seed": g.get("seed", -1), "batch_size": 1}, 1200)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    meta = {"kind": "hq", "prompt": g["prompt"], "negative": g.get("negative"), "shape": shape, "seed": seed,
            "w": w, "h": h, "from": g.get("name"), "secs": round(time.monotonic() - t0, 1)}
    meta["name"] = await asyncio.to_thread(_save, b64, meta)

    def put(d):
        imgs = d["messages"][mi].setdefault("images", [])
        k = next((i for i, x in enumerate(imgs) if x.get("name") == g.get("name")), None)
        if k is None:
            raise HTTPException(409, "the chat changed while the HQ image was rendering")
        imgs.insert(k + 1, meta)
        imgs[k]["hq"] = meta["name"]
    await asyncio.to_thread(D["update_chat"], cid, put)
    return meta
