"""GitHub for the 8080 chat (dash_github_v1).

The chat model can look things up on GitHub before it answers: your repos, files, folders, issues,
pull requests, commits and code search. It is read-only: nothing is changed on GitHub from the chat.
Changes (commits, branches, pull requests) are made in the Agent tab, where OpenCode uses git and
the gh command line tool with the same login.

How it is used in the chat:
  * Start a message with /github (for example "/github what changed in llm-dashboard this week?").
  * Or just mention GitHub, a repo, a pull request, an issue number or a github.com link
    (GITHUB_AUTO=0 turns this off, so only /github does it).
Before the reply, the model gets a few quick rounds (thinking off) in which it can call the GitHub
tools below. What it read is then given to the normal reply as a system note, so the reply streams
as usual and context-fit still trims it if it is too big. The reply starts with one italic line
naming what was read.

The login is the gh command line tool's (gh auth login, stored in ~/.config/gh/hosts.yml, mode 600),
so the dashboard, OpenCode and git all use one token. GITHUB_TOKEN in the service environment wins
if set. The token never goes to the browser or into a chat.

app.py calls setup(globals()) once; it wraps app.py's stream_llama().

Settings (environment, e.g. a llm-dashboard.service drop-in):
  GITHUB_AUTO     0 = only messages starting with /github use GitHub
  GITHUB_ROUNDS   most tool rounds before the reply, default 10
  GITHUB_MORE     times the reply may stop to read more of GitHub and then carry on, default 3
  GITHUB_TOKEN    use this token instead of gh's login
  GITHUB_API      default https://api.github.com
  AGENT_PROJECTS  where "Clone for Agent" puts repos, default ~/agent-projects
"""
import asyncio
import base64
import json
import os
import re
import shutil
import time
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static" / "github"
STATIC_FILES = {"github.js": "text/javascript", "github.css": "text/css"}
API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
AUTO_ON = os.environ.get("GITHUB_AUTO", "1") != "0"
ROUNDS = int(os.environ.get("GITHUB_ROUNDS", "10"))
MORE = int(os.environ.get("GITHUB_MORE", "3"))
PROJECTS = Path(os.environ.get("AGENT_PROJECTS", str(Path.home() / "agent-projects"))).expanduser()
RESULT_CHARS = 14_000        # one tool result, as the gathering rounds see it
TOTAL_CHARS = 90_000         # everything handed to the reply
FILE_CHARS = 60_000          # one file, as the reply sees it
NOTE_RE = re.compile(r"^[_*]🐙 GitHub[^\n]*[_*]\n*", re.M)
CMD_RE = re.compile(r"(?:^|\n\n)\s*/github\b[ \t]*", re.I)
HINT_RE = re.compile(
    r"github|git\s*hub|\brepos?\b|repositor|pull\s*requests?|\bPRs?\b|\bissue\s*#?\d+|\bcommits?\b|"
    r"\breadme\b", re.I)
REPO_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")

D = {}
_tok = {"t": 0.0, "v": "", "src": ""}
_me = {"t": 0.0, "v": None}


def setup(app_globals):
    D.update(app_globals)
    app = app_globals["app"]
    app.add_api_route("/static/github/{name}", static_file, methods=["GET"])
    app.add_api_route("/api/github/status", status, methods=["GET"])
    app.add_api_route("/api/github/token", set_token, methods=["POST"])
    app.add_api_route("/api/github/token", logout, methods=["DELETE"])
    app.add_api_route("/api/github/repos", repos, methods=["GET"])
    app.add_api_route("/api/github/clone", clone, methods=["POST"])
    if "stream_llama" in app_globals:
        orig = app_globals["stream_llama"]

        async def stream_llama(job, body, *a, **kw):
            try:
                read = await apply_github(job, body)
            except Exception as e:                   # never block a reply because of GitHub
                read = None
                print(f"github: skipped ({e!r})", flush=True)
            if read:
                job.push({"type": "content", "text": "*🐙 GitHub: " + read.replace("*", "") + "*\n\n"})
            if not read or read == "lookup failed":
                return await orig(job, body, *a, **kw)
            return await answer(job, body, orig, a, kw)

        app_globals["stream_llama"] = stream_llama


def _check(req: Request):
    fn = D.get("require_key")
    if fn:
        fn(req)


async def static_file(name: str):
    if name not in STATIC_FILES or not (STATIC_DIR / name).is_file():
        raise HTTPException(404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name], headers={"Cache-Control": "no-cache"})


# ---- login (gh's token) ----

def gh_bin():
    return shutil.which("gh") or next((p for p in ("/usr/bin/gh", "/usr/local/bin/gh", str(Path.home() / ".local/bin/gh"))
                                       if os.access(p, os.X_OK)), None)


async def run(*args, stdin=None, timeout=60, cwd=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    p = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd)
    try:
        out, err = await asyncio.wait_for(p.communicate(stdin.encode() if stdin else None), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "", "timed out"
    return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def token(fresh=False):
    if not fresh and time.time() - _tok["t"] < 300:
        return _tok["v"]
    v, src = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "", "env"
    if not v and gh_bin():
        code, out, _ = await run(gh_bin(), "auth", "token", "--hostname", "github.com", timeout=15)
        v, src = (out.strip() if code == 0 else ""), "gh"
    _tok.update(t=time.time(), v=v, src=src if v else "")
    return v


def _forget():
    _tok["t"] = 0.0
    _me.update(t=0.0, v=None)


async def gh_api(path, params=None, raw=False):
    """GET from the GitHub REST API. Returns parsed JSON (or text when raw)."""
    tok = await token()
    if not tok:
        raise RuntimeError("GitHub isn't connected (no gh login)")
    h = {"Authorization": f"Bearer {tok}", "X-GitHub-Api-Version": "2022-11-28",
         "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
         "User-Agent": "llm-dashboard"}
    url = path if path.startswith("http") else API + path
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        r = await c.get(url, params=params, headers=h)
    if r.status_code == 401:
        _forget()
        raise RuntimeError("GitHub refused the token (401). It may have expired: connect again in 🐙 GitHub.")
    if r.status_code >= 400:
        try:
            msg = r.json().get("message", "")
        except Exception:
            msg = r.text[:200]
        raise RuntimeError(f"GitHub {r.status_code} for {path}: {msg}")
    return r.text if raw else r.json()


async def me():
    if _me["v"] and time.time() - _me["t"] < 600:
        return _me["v"]
    u = await gh_api("/user")
    _me.update(t=time.time(), v={"login": u.get("login"), "name": u.get("name"), "id": u.get("id")})
    return _me["v"]


async def status(req: Request):
    _check(req)
    out = {"gh": bool(gh_bin()), "connected": False, "source": "", "projects": str(PROJECTS)}
    tok = await token(fresh=True)
    if not tok:
        return out
    out["source"] = _tok["src"]
    try:
        out.update(connected=True, **(await me()))
    except Exception as e:
        out["error"] = str(e)[:300]
    return out


async def set_token(req: Request):
    """Saves a token with gh auth login (same login the Agent tab and git use)."""
    _check(req)
    tok = str((await req.json()).get("token", "")).strip()
    if not re.fullmatch(r"(github_pat_|ghp_|gho_)[A-Za-z0-9_]{20,255}", tok):
        raise HTTPException(400, "That doesn't look like a GitHub token (github_pat_... or ghp_...)")
    gh = gh_bin()
    if not gh:
        raise HTTPException(400, "The gh tool isn't installed on LLM-Machine (run the dash_github installer)")
    code, _, err = await run(gh, "auth", "login", "--hostname", "github.com", "--git-protocol", "https",
                             "--with-token", "--insecure-storage", stdin=tok + "\n")
    if code != 0:
        raise HTTPException(400, "gh auth login failed: " + err.strip()[:300])
    await run(gh, "auth", "setup-git", "--hostname", "github.com")
    _forget()
    st = await status(req)
    await git_identity()
    return st


async def git_identity():
    """Sets git user.name/email (GitHub's private noreply address) if they aren't set yet."""
    git = shutil.which("git")
    if not git:
        return
    try:
        u = await me()
    except Exception:
        return
    code, out, _ = await run(git, "config", "--global", "user.email")
    if code != 0 or not out.strip():
        await run(git, "config", "--global", "user.email", f"{u['id']}+{u['login']}@users.noreply.github.com")
    code, out, _ = await run(git, "config", "--global", "user.name")
    if code != 0 or not out.strip():
        await run(git, "config", "--global", "user.name", u.get("name") or u["login"])


async def logout(req: Request):
    _check(req)
    if gh_bin():
        await run(gh_bin(), "auth", "logout", "--hostname", "github.com")
    _forget()
    return await status(req)


async def repos(req: Request):
    _check(req)
    try:
        rows = await gh_api("/user/repos", {"per_page": 100, "sort": "pushed", "affiliation": "owner,collaborator,organization_member"})
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return {"repos": [{"full_name": r["full_name"], "private": r.get("private"), "description": r.get("description") or "",
                       "pushed_at": r.get("pushed_at"), "url": r.get("html_url"), "default_branch": r.get("default_branch"),
                       "cloned": (PROJECTS / r["name"] / ".git").is_dir()} for r in rows]}


async def clone(req: Request):
    """Clones a repo into ~/agent-projects/<name> (or pulls it if it's already there) for the Agent tab."""
    _check(req)
    full = str((await req.json()).get("repo", "")).strip()
    if not REPO_RE.match(full):
        raise HTTPException(400, "Give the repo as owner/name")
    git = shutil.which("git")
    if not git:
        raise HTTPException(400, "git isn't installed on LLM-Machine")
    dest = PROJECTS / full.split("/", 1)[1]
    PROJECTS.mkdir(parents=True, exist_ok=True)
    if (dest / ".git").is_dir():
        code, out, err = await run(git, "-C", str(dest), "pull", "--ff-only", timeout=180)
        did = "pulled"
    elif dest.exists() and any(dest.iterdir()):
        raise HTTPException(409, f"{dest} already exists and isn't a git clone")
    else:
        code, out, err = await run(git, "clone", f"https://github.com/{full}.git", str(dest), timeout=600)
        did = "cloned"
    if code != 0:
        raise HTTPException(400, f"git {did[:-2] if did == 'pulled' else 'clone'} failed: " + (err or out).strip()[-400:])
    return {"path": str(dest), "did": did, "folder": dest.name}


# ---- tools the model can call before it answers ----

def _repo(r, owner):
    r = str(r or "").strip().strip("/")
    r = re.sub(r"^(https?://)?github\.com/", "", r)
    r = "/".join(r.split("/")[:2])
    if "/" not in r and owner:
        r = f"{owner}/{r}"
    if not REPO_RE.match(r):
        raise RuntimeError(f"bad repo name {r!r}; use owner/name")
    return r


def _cut(s, n):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + f"\n[... {len(s) - n} more characters not shown ...]"


TOOLS = [
    ("list_repos", "List repositories. Without owner: the signed-in user's own repos (newest push first).",
     {"owner": "user or org (optional)"}, []),
    ("repo_info", "Repo description, default branch, languages, stars, open issue count, and its README.",
     {"repo": "owner/name or just name"}, ["repo"]),
    ("list_files", "List files in a repo folder. recursive=true lists the whole tree (paths only).",
     {"repo": "owner/name", "path": "folder, empty for the top", "ref": "branch/tag/sha (optional)", "recursive": "true/false"}, ["repo"]),
    ("read_file", "Read one file's text.", {"repo": "owner/name", "path": "file path", "ref": "branch/tag/sha (optional)"}, ["repo", "path"]),
    ("search_code", "Search code (default branch only). Use plain words; repo narrows it.",
     {"query": "words to find", "repo": "owner/name (optional)"}, ["query"]),
    ("list_issues", "List issues or pull requests.",
     {"repo": "owner/name", "kind": "issue or pr", "state": "open, closed or all"}, ["repo"]),
    ("get_issue", "One issue or pull request with its comments; for a PR also the changed files and diff.",
     {"repo": "owner/name", "number": "issue or PR number"}, ["repo", "number"]),
    ("list_commits", "Recent commits, optionally for one file or branch.",
     {"repo": "owner/name", "path": "file (optional)", "ref": "branch (optional)", "count": "how many, default 15"}, ["repo"]),
    ("get_commit", "One commit's message and diff.", {"repo": "owner/name", "sha": "commit sha"}, ["repo", "sha"]),
]


def tool_specs():
    out = []
    for name, desc, props, req in TOOLS:
        out.append({"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "required": req,
                           "properties": {k: {"type": "string", "description": v} for k, v in props.items()}}}})
    return out


def _label(name, a):
    repo = str(a.get("repo") or a.get("owner") or "").split("/")[-1]
    if name == "read_file":
        return f"{repo}/{a.get('path', '')}"
    if name == "get_issue":
        return f"{repo} #{a.get('number')}"
    if name == "search_code":
        return f"search “{str(a.get('query', ''))[:40]}”"
    if name == "get_commit":
        return f"{repo}@{str(a.get('sha', ''))[:7]}"
    return {"list_repos": "repo list", "repo_info": repo, "list_files": f"{repo}/{a.get('path') or ''} files",
            "list_issues": f"{repo} {'PRs' if str(a.get('kind', '')).lower().startswith('p') else 'issues'}",
            "list_commits": f"{repo} commits"}.get(name, name)


async def call_tool(name, a, owner):
    if name == "list_repos":
        if a.get("owner") and a["owner"] != owner:
            rows = await gh_api(f"/users/{a['owner']}/repos", {"per_page": 100, "sort": "pushed"})
        else:
            rows = await gh_api("/user/repos", {"per_page": 100, "sort": "pushed"})
        return "\n".join(f"{r['full_name']}{' (private)' if r.get('private') else ''} | {r.get('language') or '-'} | "
                         f"pushed {str(r.get('pushed_at'))[:10]} | {(r.get('description') or '')[:120]}" for r in rows)
    if name == "repo_info":
        r = _repo(a.get("repo"), owner)
        info = await gh_api(f"/repos/{r}")
        try:
            readme = await gh_api(f"/repos/{r}/readme", raw=True)
        except RuntimeError:
            readme = "(no README)"
        langs = await gh_api(f"/repos/{r}/languages")
        keep = {k: info.get(k) for k in ("full_name", "description", "private", "default_branch", "stargazers_count",
                                         "forks_count", "open_issues_count", "pushed_at", "html_url", "license")}
        keep["license"] = (info.get("license") or {}).get("spdx_id")
        return json.dumps(keep) + "\nLanguages: " + ", ".join(langs) + "\n\nREADME:\n" + _cut(readme, 20_000)
    if name == "list_files":
        r = _repo(a.get("repo"), owner)
        ref = a.get("ref") or None
        if str(a.get("recursive", "")).lower() in ("true", "1", "yes"):
            ref = ref or (await gh_api(f"/repos/{r}"))["default_branch"]
            t = await gh_api(f"/repos/{r}/git/trees/{ref}", {"recursive": "1"})
            pre = (a.get("path") or "").strip("/")
            paths = [x["path"] + ("/" if x["type"] == "tree" else "") for x in t.get("tree", [])
                     if not pre or x["path"].startswith(pre + "/")]
            return "\n".join(paths[:1500]) + (f"\n[... {len(paths) - 1500} more]" if len(paths) > 1500 else "")
        p = (a.get("path") or "").strip("/")
        rows = await gh_api(f"/repos/{r}/contents/{p}", {"ref": ref} if ref else None)
        if isinstance(rows, dict):
            return f"{p} is a file ({rows.get('size')} bytes); use read_file."
        return "\n".join(f"{x['path']}{'/' if x['type'] == 'dir' else ''}  {x.get('size', '') if x['type'] == 'file' else ''}"
                         for x in rows)
    if name == "read_file":
        r = _repo(a.get("repo"), owner)
        p = str(a.get("path", "")).strip("/")
        ref = a.get("ref") or None
        txt = await gh_api(f"/repos/{r}/contents/{p}", {"ref": ref} if ref else None, raw=True)
        if "\x00" in txt[:4000]:
            return f"{p} is a binary file."
        return txt
    if name == "search_code":
        q = str(a.get("query", ""))[:200]
        if a.get("repo"):
            q += f" repo:{_repo(a['repo'], owner)}"
        elif owner:
            q += f" user:{owner}"
        res = await gh_api("/search/code", {"q": q, "per_page": 20})
        return "\n".join(f"{x['repository']['full_name']}: {x['path']}" for x in res.get("items", [])) or "no matches"
    if name == "list_issues":
        r = _repo(a.get("repo"), owner)
        st = a.get("state") if a.get("state") in ("open", "closed", "all") else "open"
        pr = str(a.get("kind", "")).lower().startswith("p")
        rows = await gh_api(f"/repos/{r}/{'pulls' if pr else 'issues'}", {"state": st, "per_page": 30})
        rows = [x for x in rows if pr or "pull_request" not in x]
        return "\n".join(f"#{x['number']} [{x['state']}] {x['title']} (by {x['user']['login']}, "
                         f"updated {x['updated_at'][:10]})" for x in rows) or "none"
    if name == "get_issue":
        r = _repo(a.get("repo"), owner)
        n = int(re.sub(r"\D", "", str(a.get("number", ""))) or 0)
        it = await gh_api(f"/repos/{r}/issues/{n}")
        out = [f"#{n} [{it['state']}] {it['title']} by {it['user']['login']} ({it['created_at'][:10]})\n{it.get('body') or ''}"]
        for cm in await gh_api(f"/repos/{r}/issues/{n}/comments", {"per_page": 30}):
            out.append(f"--- comment by {cm['user']['login']} ({cm['created_at'][:10]}):\n{cm.get('body') or ''}")
        if "pull_request" in it:
            pr = await gh_api(f"/repos/{r}/pulls/{n}")
            out.append(f"--- PR: {pr['head']['ref']} -> {pr['base']['ref']}, merged={pr.get('merged')}, "
                       f"+{pr.get('additions')} -{pr.get('deletions')} in {pr.get('changed_files')} files")
            for f in await gh_api(f"/repos/{r}/pulls/{n}/files", {"per_page": 50}):
                out.append(f"--- {f['filename']} ({f['status']} +{f['additions']} -{f['deletions']})\n{_cut(f.get('patch') or '', 4000)}")
        return "\n\n".join(out)
    if name == "list_commits":
        r = _repo(a.get("repo"), owner)
        prm = {"per_page": min(int(re.sub(r"\D", "", str(a.get("count") or "15")) or 15), 50)}
        if a.get("path"):
            prm["path"] = a["path"]
        if a.get("ref"):
            prm["sha"] = a["ref"]
        rows = await gh_api(f"/repos/{r}/commits", prm)
        return "\n".join(f"{x['sha'][:7]} {x['commit']['author']['date'][:10]} {x['commit']['author']['name']}: "
                         f"{x['commit']['message'].splitlines()[0][:120]}" for x in rows)
    if name == "get_commit":
        r = _repo(a.get("repo"), owner)
        c = await gh_api(f"/repos/{r}/commits/{a.get('sha')}")
        out = [f"{c['sha']} by {c['commit']['author']['name']} {c['commit']['author']['date']}\n{c['commit']['message']}"]
        for f in c.get("files", [])[:40]:
            out.append(f"--- {f['filename']} ({f['status']} +{f['additions']} -{f['deletions']})\n{_cut(f.get('patch') or '', 4000)}")
        return "\n\n".join(out)
    raise RuntimeError(f"unknown tool {name}")


# ---- the chat hook ----

def _text(m):
    c = m.get("content")
    if isinstance(c, list):
        c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return c or ""


def wants_github(text):
    """(forced, wanted): forced = the user's words start with /github."""
    tail = text[-4000:]
    if CMD_RE.search(tail):
        return True, True
    return False, AUTO_ON and bool(HINT_RE.search(tail[-1500:]))


def _strip_cmd(m):
    c = m.get("content")
    if isinstance(c, str):
        a = max(0, len(c) - 4000)
        m["content"] = (c[:a] + CMD_RE.sub(lambda x: "\n\n" if x.group(0).startswith("\n") else "", c[a:], count=1)).strip() \
            or "Look this up on GitHub."
    elif isinstance(c, list):
        for p in c:
            if isinstance(p, dict) and p.get("type") == "text" and CMD_RE.search(p.get("text", "")):
                p["text"] = CMD_RE.sub("", p["text"], count=1).strip() or "Look this up on GitHub."
                break


async def _llm(c, msgs, tools):
    body = {"messages": msgs, "tools": tools, "tool_choice": "auto", "max_tokens": 600, "temperature": 0.2,
            "stream": False, "chat_template_kwargs": {"enable_thinking": False}}
    hdr = D["llama_headers"]() if "llama_headers" in D else {}
    r = await c.post(f"{D['LLAMA_URL']}/v1/chat/completions", json=body, headers=hdr)
    if r.status_code != 200:
        raise RuntimeError(f"llama-server {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]


async def apply_github(job, body):
    """Lets the model read GitHub for the newest message; adds what it read to the system message.
    Returns a short summary of what was read, or None."""
    msgs = body.get("messages") or []
    for m in msgs:
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and "🐙 GitHub" in m["content"]:
            m["content"] = NOTE_RE.sub("", m["content"])
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if last is None:
        return None
    forced, wanted = wants_github(_text(last))
    if forced:
        _strip_cmd(last)
    if not wanted:
        return None
    if not await token():
        if forced:
            _add_system(msgs, "The user asked you to use GitHub, but GitHub isn't connected on this dashboard. "
                              "Tell them to press 🐙 GitHub in the sidebar and connect a token.")
        return None
    job.push({"type": "status", "text": "Checking GitHub"})
    try:
        return await _gather(job, body, msgs)
    except Exception as e:
        print(f"github: lookup failed ({e!r})", flush=True)
        _add_system(msgs, f"Looking this up on GitHub failed ({str(e)[:200]}). If the answer needs GitHub data, "
                          f"say that you couldn't read GitHub and why; don't guess repo contents.")
        body["messages"] = msgs
        return "lookup failed"


async def _gather(job, body, msgs):
    user = await me()
    owner = user["login"]
    convo = []
    for m in msgs[-7:]:
        if m.get("role") in ("user", "assistant"):
            t = _text(m)
            convo.append({"role": m["role"], "content": t if len(t) < 6000 else t[:2000] + "\n[...]\n" + t[-4000:]})
    sysmsg = (
        f"You are fetching GitHub data that will help answer the user's newest message. The signed-in GitHub user is "
        f"{owner}; a repo given without an owner belongs to {owner}. Call the tools to read what you need "
        f"(several calls at once are fine). github.com links in the message tell you the repo, branch and path. "
        f"Do not guess file paths: list files first when unsure. When you have enough, or if the message doesn't need "
        f"GitHub at all, reply with just the word DONE and no tool calls. Do not write the answer itself. Read "
        f"everything the answer will need now (README, docs, config, install files): after this step the answer is "
        f"written from what you fetched.")
    loop = [{"role": "system", "content": sysmsg}] + convo
    tools = tool_specs()
    got, labels, seen = [], [], set()
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=10)) as c:
        for _ in range(ROUNDS):
            msg = await _llm(c, loop, tools)
            calls = msg.get("tool_calls") or []
            if not calls:
                break
            loop.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for tc in calls[:6]:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except ValueError:
                    args = {}
                key = name + json.dumps(args, sort_keys=True)
                lab = _label(name, args)
                job.push({"type": "status", "text": f"GitHub: {lab}"[:90]})
                try:
                    res = await call_tool(name, args, owner) if key not in seen else "(already fetched above)"
                except Exception as e:
                    res = f"Error: {str(e)[:300]}"
                if key not in seen:
                    seen.add(key)
                    got.append((name, args, res))
                    if not res.startswith("Error"):
                        labels.append(lab)
                loop.append({"role": "tool", "tool_call_id": tc.get("id") or name, "content": _cut(res, RESULT_CHARS)})
            await job.save()
    if not got:
        return None
    parts, used = [], 0
    for name, args, res in got:
        room = min(FILE_CHARS if name in ("read_file", "get_issue", "get_commit") else RESULT_CHARS, TOTAL_CHARS - used)
        if room < 500:
            break
        block = f'<github tool="{name}" args=\'{json.dumps(args, ensure_ascii=False)}\'>\n{_cut(res, room)}\n</github>'
        used += len(block)
        parts.append(block)
    _add_system(msgs, (
        f"GitHub data fetched just now for this question (signed in as {owner}). Use it to answer, and name the "
        f"files, issues or commits you rely on. You can only read GitHub from this chat; if the user wants changes "
        f"made (commits, branches, pull requests), tell them the Agent tab can do it in a clone of the repo "
        f"(🐙 GitHub → Clone for Agent).\n\n" + "\n\n".join(parts)))
    body["messages"] = msgs
    short = labels[:5] + ([f"+{len(labels) - 5} more"] if len(labels) > 5 else [])
    return ", ".join(short) if short else "nothing found"


def _add_system(msgs, note):
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        msgs[0] = {**msgs[0], "content": msgs[0]["content"].rstrip() + "\n\n" + note}
    else:
        msgs.insert(0, {"role": "system", "content": note})


# ---- the reply: tool calls written as text are caught, run, and the reply carries on ----

TAG = "<tool_call>"
REMIND = ("\n\n[The GitHub data for this message is in the system message. Answer now from it. If something "
          "important is still missing, you may call a GitHub tool once more; otherwise just answer.]")


class _Guard:
    """Passes the reply's text to the page until a <tool_call> appears, then holds the rest back."""

    def __init__(self, job):
        self.real = type(job).push_text.__get__(job)
        self.buf, self.held, self.shown = "", None, ""

    def feed(self, text):
        if self.held is not None:
            self.held += text
            return
        self.buf += text
        i = self.buf.find(TAG)
        if i >= 0:
            out, self.held, self.buf = self.buf[:i], self.buf[i:], ""
            return self._out(out)
        k = next((n for n in range(min(len(TAG) - 1, len(self.buf)), 0, -1) if TAG.startswith(self.buf[-n:])), 0)
        out, self.buf = (self.buf[:-k], self.buf[-k:]) if k else (self.buf, "")
        self._out(out)

    def flush(self):
        if self.held is None and self.buf:
            self._out(self.buf)
            self.buf = ""

    def _out(self, out):
        if out:
            self.shown += out
            self.real(out)


def parse_calls(text):
    """Tool calls a model wrote as text: Qwen XML (<function=x><parameter=k>v</parameter>) or JSON."""
    calls = []
    for m in re.finditer(r"<function=([\w.-]+)>(.*?)(?:</function>|$)", text or "", re.S):
        args = {k: v.strip() for k, v in re.findall(r"<parameter=([\w.-]+)>\s*(.*?)\s*(?:</parameter>|(?=<parameter=)|$)", m.group(2), re.S)}
        calls.append((m.group(1), args))
    if not calls:
        for m in re.finditer(r"<tool_call>\s*(\{.*?\})\s*(?:</tool_call>|$)", text or "", re.S):
            try:
                j = json.loads(m.group(1))
                a = j.get("arguments") or j.get("parameters") or {}
                calls.append((j.get("name", ""), json.loads(a) if isinstance(a, str) else a))
            except (ValueError, AttributeError):
                pass
    return [(n, a if isinstance(a, dict) else {}) for n, a in calls if n in {t[0] for t in TOOLS}][:6]


def _remind(msgs, extra=""):
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if last is None:
        return
    c = last.get("content")
    if isinstance(c, str):
        last["content"] = c + REMIND + extra
    elif isinstance(c, list):
        last["content"] = c + [{"type": "text", "text": REMIND + extra}]


async def answer(job, body, orig, a, kw):
    """Streams the reply. If the model writes tool calls into it, they are run and the reply continues."""
    msgs = body["messages"]
    base = [dict(m) for m in msgs]                  # before the reminder, so each pass starts clean
    owner = (await me())["login"]
    shown, extra_parts, res = "", [], None
    for n in range(MORE + 1):
        body["messages"] = [dict(m) for m in base]
        if extra_parts:
            _add_system(body["messages"], "More GitHub data, fetched while you were answering:\n\n" + "\n\n".join(extra_parts))
        _remind(body["messages"], "" if not shown else (
            "\n\n[You already wrote this part of the answer and the user can see it:\n<<<\n" + shown[-6000:] +
            "\n>>>\nContinue straight on from where it stops. Do not repeat it or announce more lookups.]"))
        guard = _Guard(job)
        job.push_text = guard.feed
        try:
            res = await orig(job, body, *a, **kw)
        finally:
            try:
                del job.push_text
            except AttributeError:
                pass
            guard.flush()
        shown += guard.shown
        calls = parse_calls(guard.held or "")
        if not calls:
            return res
        if n == MORE:
            job.push_text("\n\n*(Qwen wanted to read more of GitHub than one reply allows; ask a follow-up to go on.)*")
            return res
        labels = []
        for name, args in calls:
            lab = _label(name, args)
            job.push({"type": "status", "text": f"GitHub: {lab}"[:90]})
            try:
                out = await call_tool(name, args, owner)
                labels.append(lab)
            except Exception as e:
                out = f"Error: {str(e)[:300]}"
            room = FILE_CHARS if name in ("read_file", "get_issue", "get_commit") else RESULT_CHARS
            extra_parts.append(f'<github tool="{name}" args=\'{json.dumps(args, ensure_ascii=False)}\'>\n{_cut(out, room)}\n</github>')
        while sum(map(len, extra_parts)) > TOTAL_CHARS and len(extra_parts) > 1:
            extra_parts.pop(0)
        job.push_text(("" if not shown.strip() else "\n" if shown.endswith("\n\n") else "\n\n") + "*🐙 GitHub: " + (", ".join(labels) or "nothing found").replace("*", "") + "*\n\n")
        await job.save()
    return res
