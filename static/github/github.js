// GitHub in the 8080 dashboard (dash_github_v1).
// A "🐙 GitHub" button in the left sidebar opens a panel: connect or disconnect your GitHub token
// (saved with gh on LLM-Machine, shared with git and the Agent tab), see your repos, start a chat
// about one ("Ask"), or clone it into ~/agent-projects so the Agent tab can change it ("Clone for Agent").
// The chat itself reads GitHub on the server; see github_tools.py.
(() => {
'use strict';
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const pageVar = name => { try { return (0, eval)(name); } catch { return undefined; } };

async function call(url, opts = {}) {
  if (opts.body && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
  opts.headers = {'Content-Type': 'application/json', ...(opts.headers || {})};
  const api = pageVar('api');
  if (typeof api === 'function') {
    const r = await api(url, opts);
    return r instanceof Response ? parse(r) : r;
  }
  return parse(await fetch(url, opts));
}
async function parse(r) {
  const t = await r.text();
  let j = null; try { j = t ? JSON.parse(t) : null; } catch { j = {text: t}; }
  if (!r.ok) throw new Error((j && (j.detail || j.error)) || `HTTP ${r.status}`);
  return j;
}

const S = {st: null, repos: [], filter: ''};

const nav = $('#app aside .nav') || $('.nav');
const btn = document.createElement('button');
btn.type = 'button';
btn.id = 'gh-btn';
btn.className = ($('#search-btn') || $('#new'))?.className || '';
btn.innerHTML = '🐙 GitHub';
btn.title = 'Your GitHub: connect, see repos, ask about one, or clone it for the Agent tab';
if (nav) nav.appendChild(btn); else { btn.classList.add('gh-float'); document.body.appendChild(btn); }

const TOKEN_URL = 'https://github.com/settings/personal-access-tokens/new';
const ov = document.createElement('div');
ov.className = 'gh-ov';
ov.hidden = true;
ov.innerHTML = `
<div class="gh-win" role="dialog" aria-label="GitHub">
  <div class="gh-head"><b>🐙 GitHub</b><span class="gh-who"></span><button class="gh-x" data-a="close" title="Close (Esc)">✕</button></div>
  <form class="gh-connect" hidden>
    <p>Connect a GitHub token so the chat can read your repos and the Agent tab can push and open pull requests.
       Make a <b>fine-grained token</b> at <a href="${TOKEN_URL}" target="_blank" rel="noopener">github.com → Settings → Developer settings → Fine-grained tokens</a>:
       pick your repos, then give <i>Contents</i>, <i>Pull requests</i> and <i>Issues</i> “Read and write” (<i>Metadata</i> read is added for you).</p>
    <div class="gh-row"><input name="token" type="password" placeholder="github_pat_…" autocomplete="off" spellcheck="false">
      <button type="submit">Connect</button></div>
    <p class="gh-small">The token is saved by <code>gh auth login</code> in ~/.config/gh on LLM-Machine (only your user can read it). It is never shown in the page or sent to the model.</p>
  </form>
  <div class="gh-main" hidden>
    <div class="gh-bar"><input class="gh-filter" placeholder="Filter repos…" autocomplete="off">
      <button data-a="refresh" title="Reload the list">↻</button><button data-a="logout" class="gh-weak">Disconnect</button></div>
    <div class="gh-list"></div>
    <div class="gh-help">In any chat, start a message with <code>/github</code> (or just mention a repo, PR or issue) and the model reads GitHub before it answers.
      The chat only reads. To change code, use <b>Clone for Agent</b>, then in the Agent tab start a task with that folder name.</div>
  </div>
  <div class="gh-msg"></div>
</div>`;
document.body.appendChild(ov);
const msg = (t, bad) => { const m = $('.gh-msg', ov); m.textContent = t || ''; m.classList.toggle('bad', !!bad); };

function when(iso) {
  if (!iso) return '';
  const d = (Date.now() - new Date(iso)) / 864e5;
  return d < 1 ? 'today' : d < 2 ? 'yesterday' : d < 30 ? `${Math.floor(d)} days ago` : new Date(iso).toLocaleDateString();
}

function render() {
  const st = S.st || {};
  $('.gh-who', ov).innerHTML = st.connected ? `signed in as <b>${esc(st.login)}</b>${st.source === 'env' ? ' (GITHUB_TOKEN)' : ''}`
    : st.gh === false ? 'gh tool not installed on LLM-Machine' : 'not connected';
  $('.gh-connect', ov).hidden = !!st.connected;
  $('.gh-main', ov).hidden = !st.connected;
  $('[data-a=logout]', ov).hidden = st.source === 'env';
  const f = S.filter.toLowerCase();
  const rows = S.repos.filter(r => !f || (r.full_name + ' ' + r.description).toLowerCase().includes(f));
  $('.gh-list', ov).innerHTML = rows.map(r => `
    <div class="gh-item" data-repo="${esc(r.full_name)}">
      <div class="gh-t"><b>${esc(r.full_name)}</b>${r.private ? '<span class="gh-tag">private</span>' : ''}<span class="gh-when">${esc(when(r.pushed_at))}</span></div>
      ${r.description ? `<div class="gh-d">${esc(r.description)}</div>` : ''}
      <div class="gh-acts"><button data-a="ask">💬 Ask</button>
        <button data-a="clone">${r.cloned ? '⬇ Pull for Agent' : '⬇ Clone for Agent'}</button>
        <a href="${esc(r.url)}" target="_blank" rel="noopener">Open ↗</a></div>
    </div>`).join('') || `<div class="gh-none">${S.repos.length ? 'No repo matches.' : 'No repos found for this token.'}</div>`;
}

async function load() {
  msg('Loading…');
  try {
    S.st = await call('/api/github/status');
    S.repos = S.st.connected ? (await call('/api/github/repos')).repos : [];
    msg(S.st.error || '', !!S.st.error);
  } catch (e) { msg(e.message, true); }
  render();
}

function open() { ov.hidden = false; load(); }
function close() { ov.hidden = true; }
btn.addEventListener('click', open);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !ov.hidden) close(); });
ov.addEventListener('mousedown', e => { if (e.target === ov) close(); });
$('.gh-filter', ov).addEventListener('input', e => { S.filter = e.target.value; render(); });

$('.gh-connect', ov).addEventListener('submit', async e => {
  e.preventDefault();
  const f = e.target, tok = f.token.value.trim();
  if (!tok) return;
  msg('Checking the token with GitHub…');
  try {
    S.st = await call('/api/github/token', {method: 'POST', body: {token: tok}});
    f.token.value = '';
    await load();
    if (S.st.connected) msg(`Connected as ${S.st.login}. git and the Agent tab use this login too.`);
  } catch (err) { msg(err.message, true); }
});

ov.addEventListener('click', async e => {
  const b = e.target.closest('[data-a]');
  if (!b) return;
  const a = b.dataset.a, repo = b.closest('[data-repo]')?.dataset.repo;
  if (a === 'close') return close();
  if (a === 'refresh') return load();
  if (a === 'logout') {
    if (!confirmInline(b, 'Really disconnect?')) return;
    try { S.st = await call('/api/github/token', {method: 'DELETE'}); S.repos = []; render(); msg('Disconnected (gh auth logout).'); }
    catch (err) { msg(err.message, true); }
    return;
  }
  if (a === 'ask') {
    const box = $('#inp') || $('#compose textarea');
    if (box) {
      box.value = `/github ${repo} ` + box.value.replace(/^\/github\s+\S+\s*/, '');
      box.dispatchEvent(new Event('input', {bubbles: true}));
      close(); box.focus(); box.setSelectionRange(box.value.length, box.value.length);
    }
    return;
  }
  if (a === 'clone') {
    b.disabled = true; msg(`Getting ${repo}…`);
    try {
      const r = await call('/api/github/clone', {method: 'POST', body: {repo}});
      msg(`${r.did === 'pulled' ? 'Updated' : 'Cloned'} into ${r.path.replace(/^\/home\/[^/]+/, '~')}. In the Agent tab, start a new task with folder “${r.folder}”.`);
      const it = S.repos.find(x => x.full_name === repo); if (it) it.cloned = true; render();
    } catch (err) { msg(err.message, true); }
    b.disabled = false;
  }
});

// Two-click confirm without a browser dialog.
function confirmInline(b, text) {
  if (b.dataset.armed) { delete b.dataset.armed; b.textContent = b.dataset.label; return true; }
  b.dataset.label = b.textContent; b.dataset.armed = '1'; b.textContent = text;
  setTimeout(() => { if (b.dataset.armed) { delete b.dataset.armed; b.textContent = b.dataset.label; } }, 4000);
  return false;
}
})();
