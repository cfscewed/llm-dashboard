"""Keeps every chat request inside the model's context window (added by dash_files_v2).

Before a reply is streamed, the request is measured with llama-server's own tokenizer. If the
chat history plus attached files plus room for the reply won't fit, it:
  1. cuts the middle out of the largest messages first (attached file text), evenly, keeping the
     start of each attachment and the end of each message (where the user's own words are);
  2. if that isn't enough, drops the oldest turns (the system message and the newest question stay).
The reply starts with one short italic line saying what was trimmed. If llama-server still answers
"exceeds the available context size", that raw error is replaced with a plain explanation.

app.py calls setup(globals()) once; it wraps app.py's stream_llama().

Settings (environment, e.g. the llm-dashboard.service drop-in):
  CTX_REPLY_RESERVE   tokens kept free for the reply incl. thinking, default 16384
  CTX_SIZE            context size if llama-server's /props can't be read, default 131072
  CTX_FIT             set to 0 to turn this off
"""
import asyncio
import time

import httpx

RESERVE = int(__import__("os").environ.get("CTX_REPLY_RESERVE", "16384"))
FALLBACK_CTX = int(__import__("os").environ.get("CTX_SIZE", "131072"))
ON = __import__("os").environ.get("CTX_FIT", "1") != "0"
MSG_OVERHEAD = 8          # chat-template tokens around each message
MIN_KEEP = 1500           # never cut a message below this many tokens
ATTACH_TOKENS = 4000      # a message bigger than this is treated as holding attached files
CUT_NOTE = "\n\n[... {n} characters of attached text cut here so the chat fits the model's context ...]\n\n"

D = {}
_ctx = {"n": 0, "t": 0.0}


def setup(app_globals):
    D.update(app_globals)
    if not ON or "stream_llama" not in app_globals:
        return
    orig = app_globals["stream_llama"]

    async def stream_llama(job, body, *a, **kw):
        try:
            note = await fit(body)
        except Exception as e:                    # never block a reply because measuring failed
            note = None
            print(f"context_fit: skipped ({e!r})", flush=True)
        if note:
            job.push({"type": "content", "text": f"_{note}_\n\n"})
        push = job.push

        def friendly(ev):
            msg = str(ev.get("message") or ev.get("text") or "") if isinstance(ev, dict) else ""
            if isinstance(ev, dict) and ev.get("type") == "error" and "exceeds the available context" in msg:
                ev = {**ev, "message": "This chat is too long for the model's context, even after trimming. "
                                       "Start a new chat, or attach fewer or smaller files."}
            return push(ev)
        job.push = friendly
        try:
            return await orig(job, body, *a, **kw)
        finally:
            try:
                del job.push                      # back to the class method
            except AttributeError:
                job.push = push

    app_globals["stream_llama"] = stream_llama


def _headers():
    k = D.get("LLAMA_KEY")
    return {"Authorization": f"Bearer {k}"} if k else {}


async def ctx_size(c):
    if _ctx["n"] and time.monotonic() - _ctx["t"] < 60:
        return _ctx["n"]
    n = 0
    try:
        p = (await c.get(f"{D['LLAMA_URL']}/props", headers=_headers())).json()
        n = int((p.get("default_generation_settings") or {}).get("n_ctx") or p.get("n_ctx") or 0)
    except Exception:
        pass
    _ctx.update(n=n or FALLBACK_CTX, t=time.monotonic())
    return _ctx["n"]


async def count(c, text):
    if not text:
        return 0
    try:
        r = await c.post(f"{D['LLAMA_URL']}/tokenize", json={"content": text}, headers=_headers())
        r.raise_for_status()
        return len(r.json()["tokens"])
    except Exception:
        return len(text) // 3 + 1                 # code-heavy text runs ~3 characters per token


def _text(m):
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _cut(text, keep_chars, tail):
    """Keeps the start and the last `tail` characters, cutting the middle."""
    if len(text) <= keep_chars:
        return text
    tail = min(tail, keep_chars // 2)
    head = max(0, keep_chars - tail)
    n = len(text) - head - tail
    return text[:head] + CUT_NOTE.format(n=f"{n:,}") + text[len(text) - tail:]


async def fit(body):
    """Trims body['messages'] in place. Returns a one-line note when something was trimmed."""
    msgs = body.get("messages") or []
    if not msgs:
        return None
    async with httpx.AsyncClient(timeout=60) as c:
        n_ctx = await ctx_size(c)
        reserve = min(max(int(body.get("max_tokens") or 0), RESERVE), n_ctx // 3)
        budget = n_ctx - reserve
        toks = list(await asyncio.gather(*(count(c, _text(m)) for m in msgs)))
        total = sum(toks) + MSG_OVERHEAD * len(msgs)
        if total <= budget:
            return None
        before = total

        last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=len(msgs) - 1)
        dropped = 0

        def floor_size():                         # size if every long message were cut to MIN_KEEP
            return sum(min(t, MIN_KEEP) if isinstance(m.get("content"), str) and m.get("role") != "system" else t
                       for m, t in zip(msgs, toks)) + MSG_OVERHEAD * len(msgs)

        # 1. Too many turns to fit even with everything shortened: drop the oldest turns first.
        while floor_size() > budget:
            k = next((i for i, m in enumerate(msgs) if m.get("role") != "system" and i < last_user), None)
            if k is None:
                break
            toks.pop(k)
            msgs.pop(k)
            last_user -= 1
            dropped += 1

        # Plain old chat turns (not attachments) go before any attached text gets cut.
        while sum(toks) + MSG_OVERHEAD * len(msgs) > budget:
            k = next((i for i, m in enumerate(msgs) if m.get("role") != "system" and i < last_user), None)
            if k is None or toks[k] > ATTACH_TOKENS:
                break
            toks.pop(k)
            msgs.pop(k)
            last_user -= 1
            dropped += 1

        # 2. Cap the biggest messages at one level, evenly (water-filling). Only plain-text messages.
        fixed = MSG_OVERHEAD * len(msgs) + sum(t for m, t in zip(msgs, toks) if not isinstance(m.get("content"), str))
        sizes = [t for m, t in zip(msgs, toks) if isinstance(m.get("content"), str)]
        room = budget - fixed
        cap = None
        if sizes and sum(min(t, MIN_KEEP) for t in sizes) <= room:
            lo, hi = MIN_KEEP, max(sizes)
            while lo < hi:                          # largest cap that fits
                mid = (lo + hi + 1) // 2
                if sum(min(t, mid) for t in sizes) <= room:
                    lo = mid
                else:
                    hi = mid - 1
            cap = lo
        cut_files = 0
        for i, m in enumerate(msgs):
            t, s = toks[i], m.get("content")
            if not isinstance(s, str) or m.get("role") == "system":
                continue
            limit = cap if cap is not None else MIN_KEEP
            if t <= limit:
                continue
            for factor in (0.97, 0.9, 0.8, 0.65):   # re-measure; character/token ratios vary
                new = _cut(s, int(len(s) * limit / t * factor), 2000 if i == last_user else 600)
                nt = await count(c, new)
                if nt <= limit:
                    break
            msgs[i] = {**m, "content": new}
            toks[i] = nt
            cut_files += 1
        total = sum(toks) + MSG_OVERHEAD * len(msgs)

        # 3. Still too big (e.g. measuring was off): drop more of the oldest turns.
        while total > budget:
            k = next((i for i, m in enumerate(msgs) if m.get("role") != "system" and i < last_user), None)
            if k is None:
                break
            total -= toks.pop(k) + MSG_OVERHEAD
            msgs.pop(k)
            last_user -= 1
            dropped += 1
        # Qwen's template wants the first message after the system message to be the user's.
        while True:
            k = 1 if msgs and msgs[0].get("role") == "system" else 0
            if len(msgs) - k <= 1 or msgs[k].get("role") == "user":
                break
            total -= toks.pop(k) + MSG_OVERHEAD
            msgs.pop(k)
            dropped += 1
        body["messages"] = msgs

    parts = []
    if cut_files:
        parts.append(f"cut the middle of {cut_files} long message{'s' if cut_files != 1 else ''} / attachment{'s' if cut_files != 1 else ''}")
    if dropped:
        parts.append(f"left out the {dropped} oldest message{'s' if dropped != 1 else ''}")
    if not parts:
        return None
    return (f"Trimmed to fit the model's {round(n_ctx / 1000)}k context ({before // 1000}k → {total // 1000}k tokens): "
            + " and ".join(parts) + ".")
