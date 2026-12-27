# llm-dashboard

A web dashboard for a local llama.cpp server: chat with web search, diagrams, images, file reading and a coding agent, plus a live status panel.
Built for a dual Tesla P100 server running Qwen 3.8 27B and Qwen4 35B-A3B, but works with any `llama-server`.
A V100 version of the whole server, with this dashboard built in, is at [v100-llm-server](https://github.com/cfscewed/v100-llm-server).

**Chat**
- Server-side chat history; replies keep running on the server if you switch chats or close the page
- Markdown answers, live tokens/s, thinking shown separately
- Web search through SearXNG: the model decides per message whether it needs the web; sources listed under each answer
- Diagrams: Mermaid and SVG code in a reply is drawn in place (Mermaid is bundled in `static/`); a diagram that won't draw is repaired by the model once
- Images: the model can decide to make an image, through an optional image service (`SWAP_URL`)
- Attachments: images, PDFs, Office files and archives (zip, tar, gz...), unpacked and read on the server
- Long requests are measured with llama-server's tokenizer and trimmed to fit the context
- Optional KiCad design route: "design a board..." requests go to a local KiCad agent (`KICAD_AGENT_DIR`)

**GitHub**
- The chat can read your GitHub before it answers: repos, files, folders, issues, pull requests with diffs, commits and code search. Start a message with `/github`, or just mention a repo, PR, issue or commit. Read-only
- 🐙 GitHub panel in the sidebar: connect a token, list your repos, ask about one, or clone it into `~/agent-projects` for the Agent tab
- One login for everything: the token is stored by `gh auth login` (`~/.config/gh/hosts.yml`), and git, the Agent tab and OpenCode use it to push and open pull requests. It never goes to the browser or the model
- `opencode-skills/github-workflow` teaches OpenCode the branch, commit, push, `gh pr create` routine

**Models**
- Model picker next to Send: switches llama-server between the units in `/etc/llm-models` (through `llm-switch`), with a status dot
- Tokens per model (today, 7 days, all time) and last speed, read from llama-server `--metrics`
- Slot mode: 1 slot (full context) or 2 slots (two chats at once), through `llama-np`

**Agent tab**
- A coding agent tab backed by a local [OpenCode](https://opencode.ai) server (`opencode-agent.service`)

**Machine**
- GPU temperature, power and VRAM; CPU, RAM, disk, uptime and how the machine last stopped; systemd service states
- Fans: ARCTIC 10-port controller channels when [arctic-fan-control](https://github.com/cfscewed/arctic-fan-control) is installed, plus motherboard fans with Max/Auto
- Optional TP-Link Tapo/Kasa energy plug: wall power and cost at your price per kWh
- Restart and shutdown buttons

## Files

| File | What it is |
| --- | --- |
| `app.py` | FastAPI server: chat, status, model switch, fans, power |
| `index.html` | The page |
| `chat_extras.py`, `static/chat_extras.{js,css}`, `static/mermaid.min.js` | Diagrams and images in the chat |
| `file_reader.py`, `static/files/file_reader.js` | Archive, PDF and Office attachments |
| `context_fit.py` | Trims requests to fit the context |
| `agent_tab.py`, `static/agent/` | Agent tab (OpenCode proxy) |
| `github_tools.py`, `static/github/` | GitHub lookups in the chat and the 🐙 GitHub panel |
| `opencode-skills/github-workflow/SKILL.md` | OpenCode skill for git and gh (copy to `~/.config/opencode/skills/`) |
| `llm-dashboard.sudoers` | Sudo rule for the power, fan, model and slot buttons |

## Install

```bash
git clone https://github.com/cfscewed/llm-dashboard ~/llm-dashboard
cd ~/llm-dashboard
python3 -m venv .venv
.venv/bin/pip install fastapi uvicorn httpx psutil pypdf python-multipart
# optional:  .venv/bin/pip install openpyxl      # .xlsx attachments
# optional:  .venv/bin/pip install python-kasa   # energy plug
```

Put the settings in `/etc/llm-dashboard.env` (root-only, `chmod 600`) and run
`.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8080` from a systemd service. The page asks once for an
access key: `DASH_KEY`, or your `LLAMA_API_KEY` if `DASH_KEY` isn't set. The restart, shutdown, fan, model and
slot buttons need the sudoers rule in `llm-dashboard.sudoers` (instructions inside the file). Start llama-server
with `--metrics` for the per-model token counts.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLAMA_URL` | `http://127.0.0.1:8080` | llama-server address (set it to your server, e.g. `http://127.0.0.1:8090`) |
| `LLAMA_API_KEY` | none | llama-server `--api-key` |
| `DASH_KEY` | `LLAMA_API_KEY` | Key the page asks for |
| `MODEL_NAME` | `Qwen3.8-27B Q6_K` | Name on the Model card when no model unit matches |
| `SEARXNG_URL` | `http://127.0.0.1:8888` | SearXNG for web search (enable the `json` format in its `settings.yml`) |
| `CHAT_DIR` | `~/llm-dashboard/chats` | Where chats are saved |
| `LLM_MODELS_DIR` | `/etc/llm-models` | One llama-server unit per model, for the model picker |
| `LLM_SWITCH` | `/usr/local/sbin/llm-switch` | Copies a unit from `LLM_MODELS_DIR` over `llama-server.service` and restarts it |
| `LLAMA_UNIT` | `/etc/systemd/system/llama-server.service` | Live unit, compared with `LLM_MODELS_DIR` to find the running model |
| `TOKENS_BY_MODEL` | `tokens_by_model.json` next to `app.py` | Per-model token counts |
| `DIAGRAMS` | `1` | `0` turns diagram drawing off |
| `DIAGRAM_FIX` | `1` | Let the model repair a diagram that won't draw |
| `PRESENCE_PENALTY` | `0` | Leave at 0: higher values glued text onto diagrams |
| `SWAP_URL`, `SWAP_API_KEY` | none | Optional image service for model-made images |
| `IMAGINE_DIR` | `~/llm-dashboard/images` | Where images are saved |
| `FILES_MAX_CHARS` | `240000` | Characters kept per attached file |
| `CTX_FIT`, `CTX_REPLY_RESERVE` | `1`, `16384` | Context trimming on/off, tokens kept free for the reply |
| `OPENCODE_URL`, `OPENCODE_PASSWORD` | none | OpenCode server for the Agent tab |
| `GITHUB_AUTO` | `1` | `0` = only messages starting with `/github` read GitHub |
| `GITHUB_ROUNDS` | `10` | GitHub lookup rounds before a reply |
| `GITHUB_MORE` | `3` | Times a reply may stop to read more of GitHub and carry on |
| `GITHUB_TOKEN` | gh's login | Token for the chat's GitHub lookups, if you don't use `gh auth login` |
| `KICAD_AGENT_DIR` | `~/kicad-agent` | Optional KiCad design agent |
| `PLUG_IP`, `TAPO_EMAIL`, `TAPO_PASSWORD` | none | Optional energy plug |

The Services card lists `llama-server`, `llm-dashboard` and `p100-power` (edit `SERVICE_UNITS` near the top of `app.py` to change them).

## GitHub setup

1. Make a fine-grained token at github.com → Settings → Developer settings → Fine-grained tokens: pick your repos and give
   *Contents*, *Pull requests* and *Issues* "Read and write" (add *Actions* read for CI status).
2. Install the GitHub CLI (`sudo apt install gh` from [cli.github.com](https://github.com/cli/cli/blob/trunk/docs/install_linux.md)) on the dashboard machine.
3. Either paste the token in the 🐙 GitHub panel, or run
   `gh auth login --with-token --insecure-storage < token.txt && gh auth setup-git` as the user the dashboard runs as.
   (`--insecure-storage` keeps it in `~/.config/gh/hosts.yml`, mode 600, so system services can read it without a desktop keyring.)
4. For OpenCode: `mkdir -p ~/.config/opencode/skills && cp -r opencode-skills/github-workflow ~/.config/opencode/skills/`

Never commit your env file or API keys.
