// Agent mode (dash_agent_v4): a coding agent (OpenCode + local Qwen) inside the 8080 dashboard.
// A Chats / Agent switch in the left sidebar swaps the chat list and chat column for the agent's.
// Talks to /api/agent/* on the dashboard, which proxies to opencode-agent.service.
(() => {
'use strict';
const PROVIDER = 'llm-machine';
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
// The page's own helpers may be top-level const/function, so look them up by name, not on window.
const pageFn = name => { try { const f = (0, eval)(name); return typeof f === 'function' ? f : null; } catch { return null; } };
const md = s => { const f = pageFn('fmt'); return f ? f(s) : `<p>${esc(s).replace(/\n/g, '<br>')}</p>`; };
const base = p => String(p || '').split('/').filter(Boolean).pop() || p || '';
const ago = t => {
  if (!t) return '';
  const s = (Date.now() - (t > 1e12 ? t : t * 1000)) / 1000;
  return s < 60 ? 'now' : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`;
};

// ---- calls (reuse the page's api() so its key goes along) ----
async function call(url, opts = {}) {
  if (opts.body && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
  opts.headers = {'Content-Type': 'application/json', ...(opts.headers || {})};
  const api = pageFn('api');
  const r = api ? await api(url, opts) : await fetch(url, opts);
  if (r instanceof Response) {
    const txt = await r.text();
    let j = null; try { j = txt ? JSON.parse(txt) : null; } catch { j = {text: txt}; }
    if (!r.ok) throw new Error((j && (j.detail || j.error || j.message)) || `HTTP ${r.status}`);
    return j;
  }
  return r;
}
const oc = (p, opts) => call('/api/agent/oc/' + p, opts);
const unwrap = j => (j && typeof j === 'object' && 'data' in j) ? j.data : j;
const sidPath = (id, rest = '') => `session/${encodeURIComponent(id)}${rest}`;

// ---- state ----
const S = {on: false, sessions: [], cur: null, msgs: [], live: new Map(), perms: [], busy: new Set(),
           models: [], err: '', home: '', diff: null, showDiff: false, server: null};

// ---- find the page's layout ----
const app = $('#app');
const leftAside = app && ($('#app > aside:not(.right)') || $('#list')?.closest('aside'));
let midCol = $('#msgs');
while (midCol && midCol.parentElement && midCol.parentElement !== app) midCol = midCol.parentElement;
const docked = !!(app && leftAside && midCol && midCol.parentElement === app);

// ---- DOM: sidebar switch + agent sidebar ----
const sw = document.createElement('div');
sw.className = 'ag-switch';
sw.innerHTML = `<button data-mode="chat" class="on">💬 Chats</button><button data-mode="agent">🤖 Agent</button>`;
const side = document.createElement('div');
side.className = 'ag-side';
side.hidden = true;
side.innerHTML = `<div class="nav ag-nav"><button data-a="new">＋ New task</button></div>
  <div class="ag-list"></div><div class="ag-foot"></div>`;
const main = document.createElement('section');
main.className = 'ag-main';
main.hidden = true;
main.innerHTML = `
  <div class="ag-top">
    <div class="ag-title"></div>
    <div class="ag-tools">
      <span class="ag-state"></span>
      <label class="ag-pill" title="Model for this task. Switch the loaded model in the dashboard first."><span>🧠</span><select class="ag-model"></select></label>
      <button class="ag-pill ag-chg" data-a="diff" hidden>± Changes</button>
      <button class="ag-pill ag-stop" data-a="stop" hidden>■ Stop</button>
    </div>
  </div>
  <div class="ag-body">
    <div class="ag-scroll"><div class="ag-thread"></div><div class="ag-perms"></div></div>
    <div class="ag-diff" hidden></div>
  </div>
  <form class="ag-compose">
    <div class="ag-box">
      <textarea rows="1" placeholder="Ask the agent to build, fix or explain something…"></textarea>
      <button type="submit" class="ag-send" title="Send (Enter)">↑</button>
    </div>
    <div class="ag-hint"><span class="ag-where"></span><span>Enter to send · Shift+Enter for a new line</span></div>
  </form>
  <div class="ag-modal" hidden>
    <form class="ag-card">
      <h3>New agent task</h3>
      <label>Project folder<input name="folder" required autocomplete="off"></label>
      <div class="ag-mhint"></div>
      <div class="ag-recent"></div>
      <label>Model<select name="model"></select></label>
      <div class="ag-row"><button type="button" data-a="cancel">Cancel</button><button type="submit" class="pri">Start task</button></div>
    </form>
  </div>`;

if (docked) {
  const brand = $('.brand', leftAside);
  (brand ? brand.after(sw) : leftAside.prepend(sw));
  leftAside.appendChild(side);
  midCol.after(main);
} else {                                   // unknown layout: fall back to a full-screen view
  document.body.classList.add('ag-float');
  sw.classList.add('ag-floatsw');
  document.body.appendChild(sw);
  const wrap = document.createElement('div');
  wrap.className = 'ag-overlay';
  wrap.append(side, main);
  document.body.appendChild(wrap);
}
const thread = $('.ag-thread', main), scroller = $('.ag-scroll', main), permsEl = $('.ag-perms', main);
const list = $('.ag-list', side), ta = $('textarea', main), modelSel = $('.ag-model', main);
const modal = $('.ag-modal', main), mform = $('.ag-card', main), diffEl = $('.ag-diff', main);

// ---- mode switch ----
const chatOnly = () => leftAside ? [...leftAside.children].filter(el => el !== sw && el !== side && !el.classList.contains('brand')) : [];
function setMode(agent) {
  S.on = agent;
  sw.querySelectorAll('button').forEach(b => b.classList.toggle('on', (b.dataset.mode === 'agent') === agent));
  document.body.classList.toggle('agent-mode', agent);
  if (docked) {
    chatOnly().forEach(el => { if (agent) { el.dataset.agHide = el.style.display; el.style.display = 'none'; } else { el.style.display = el.dataset.agHide || ''; } });
    midCol.style.display = agent ? 'none' : '';
  }
  side.hidden = main.hidden = !agent;
  if (agent) { if (location.hash !== '#agent') history.replaceState(null, '', '#agent'); start(); setTimeout(() => ta.focus(), 50); }
  else if (location.hash === '#agent') history.replaceState(null, '', location.pathname + location.search);
}
sw.addEventListener('click', e => { const b = e.target.closest('[data-mode]'); if (b) setMode(b.dataset.mode === 'agent'); });

// ---- startup ----
let started = false;
async function start() {
  if (started) { refreshSessions(); return; }
  started = true;
  try { S.server = await (await fetch('/api/agent/status')).json(); } catch { S.server = {ok: false, error: 'Agent server not reachable'}; }
  foot();
  try {
    const all = unwrap(await oc('model')) || [];
    S.models = all.filter(m => m.providerID === PROVIDER);
    if (!S.models.length) S.models = all;
  } catch (e) { S.err = e.message; }
  fillModels(modelSel);
  try { S.home = (await call('/api/agent/projects')).home; } catch {}
  connect();
  await refreshSessions();
  if (S.sessions[0]) openSession(S.sessions[0].id); else render();
}
function foot() {
  const s = S.server || {};
  $('.ag-foot', side).innerHTML = s.ok ? `<span class="ok">●</span> OpenCode ${esc(s.version || '')} · local Qwen`
                                       : `<span class="bad">●</span> ${esc(s.error || 'Agent server down')}`;
}
function fillModels(sel, chosen) {
  sel.innerHTML = S.models.map(m => `<option value="${esc(m.providerID)}|${esc(m.id)}">${esc((m.name || m.id).replace(/ \(local\)$/, ''))}</option>`).join('');
  if (chosen) sel.value = `${chosen.providerID}|${chosen.id}`;
}

// ---- sessions (grouped by project folder) ----
async function refreshSessions() {
  try { S.sessions = unwrap(await oc('session?limit=80&order=desc&parentID=null')) || []; }
  catch (e) { S.sessions = []; S.err = e.message; }
  renderList();
}
function renderList() {
  if (!S.sessions.length) { list.innerHTML = '<div class="pempty ag-empty">No agent tasks yet</div>'; return; }
  const groups = new Map();
  for (const s of S.sessions) {
    const dir = s.location && s.location.directory || '';
    if (!groups.has(dir)) groups.set(dir, []);
    groups.get(dir).push(s);
  }
  list.innerHTML = [...groups].map(([dir, ss]) => `<div class="glabel ag-glabel" title="${esc(dir)}">📁 ${esc(base(dir))}</div>` +
    ss.map(s => {
      const on = S.cur && S.cur.id === s.id ? ' on' : '';
      const busy = S.busy.has(s.id) ? '<span class="ag-dot"></span>' : '';
      const t = s.time && (s.time.updated || s.time.created);
      return `<div class="item ag-item${on}" data-s="${esc(s.id)}">${busy}<span class="t">${esc(s.title || 'New task')}</span><span class="w">${esc(ago(t))}</span></div>`;
    }).join('')).join('');
}
async function openSession(id) {
  S.err = ''; S.diff = null;
  try { S.cur = unwrap(await oc(sidPath(id))); } catch (e) { S.err = e.message; return render(); }
  S.live.clear();
  await loadMessages();
  try { S.perms = unwrap(await oc(sidPath(id, '/permission'))) || []; } catch { S.perms = []; }
  if (S.cur.model) fillModels(modelSel, S.cur.model);
  renderList();
  render();
  loadDiff();
  ta.focus();
}
async function loadMessages() {
  if (!S.cur) return;
  // OpenCode caps limit at 200: take the newest 200, oldest first.
  try { S.msgs = (unwrap(await oc(sidPath(S.cur.id, '/message?limit=200&order=desc'))) || []).reverse(); }
  catch (e) { S.msgs = []; S.err = e.message; }
}
async function loadDiff() {
  if (!S.cur) return;
  try { S.diff = unwrap(await oc(sidPath(S.cur.id, '/diff'))) || []; } catch { S.diff = null; }
  renderDiff();
}

// ---- new task ----
function newTask() {
  fillModels(mform.model, S.cur && S.cur.model);
  const d = new Date();
  mform.folder.value = `task-${d.getMonth() + 1}-${d.getDate()}-${d.getHours()}${String(d.getMinutes()).padStart(2, '0')}`;
  $('.ag-mhint', mform).textContent = `A plain name makes a new folder in ${S.home || '~/agent-projects'}. A full path (in your home folder) works on an existing project.`;
  const dirs = [...new Set(S.sessions.map(s => s.location && s.location.directory).filter(Boolean))].slice(0, 6);
  $('.ag-recent', mform).innerHTML = dirs.length ? 'Recent: ' + dirs.map(d => `<button type="button" data-dir="${esc(d)}">${esc(base(d))}</button>`).join('') : '';
  modal.hidden = false;
  mform.folder.select();
}
mform.addEventListener('click', e => { const b = e.target.closest('[data-dir]'); if (b) mform.folder.value = b.dataset.dir; });
mform.addEventListener('submit', async e => {
  e.preventDefault();
  const [providerID, id] = mform.model.value.split('|');
  try {
    const dir = (await call('/api/agent/projects', {method: 'POST', body: {folder: mform.folder.value}})).path;
    const s = unwrap(await oc('session', {method: 'POST', body: {location: {directory: dir}, model: {id, providerID}}}));
    modal.hidden = true;
    await refreshSessions();
    await openSession(s.id);
  } catch (err) { $('.ag-mhint', mform).innerHTML = `<span class="ag-bad">⚠ ${esc(err.message || err)}</span>`; }
});

// ---- send / stop / model ----
$('.ag-compose', main).addEventListener('submit', e => { e.preventDefault(); send(); });
ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } });
ta.addEventListener('input', grow);
function grow() { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 240) + 'px'; }
async function send(text) {
  text = (text ?? ta.value).trim();
  if (!text) return;
  if (!S.cur) { S.pendingText = text; newTask(); return; }
  ta.value = ''; grow();
  S.msgs.push({id: 'local-' + Date.now(), type: 'user', text, pending: true});
  S.busy.add(S.cur.id); S.err = '';
  render();
  try { await oc(sidPath(S.cur.id, '/prompt'), {method: 'POST', body: {text}}); }
  catch (e) { S.busy.delete(S.cur.id); ta.value = text; S.err = e.message; render(); }
}
async function stop() {
  if (!S.cur) return;
  try { await oc(sidPath(S.cur.id, '/interrupt'), {method: 'POST'}); } catch (e) { S.err = e.message; render(); }
}
modelSel.addEventListener('change', async () => {
  if (!S.cur) return;
  const [providerID, id] = modelSel.value.split('|');
  try { await oc(sidPath(S.cur.id, '/model'), {method: 'POST', body: {model: {id, providerID}}}); }
  catch (e) { S.err = e.message; render(); }
});

// ---- permissions ----
permsEl.addEventListener('click', async e => {
  const b = e.target.closest('[data-perm]');
  if (!b) return;
  const [rid, decision] = b.dataset.perm.split('|');
  const p = S.perms.find(x => x.id === rid);
  if (!p) return;
  permsEl.querySelectorAll('button').forEach(x => { x.disabled = true; });
  try {
    await oc(sidPath(p.sessionID, `/permission/${encodeURIComponent(rid)}/reply`), {method: 'POST', body: {decision}});
    S.perms = S.perms.filter(x => x.id !== rid);
  } catch (err) { S.err = err.message; }
  render();
});
const ACTION = {bash: 'run a command', edit: 'edit a file', write: 'write a file', read: 'read a file',
                webfetch: 'fetch a web page', external_directory: 'work outside the project folder'};
function renderPerms() {
  const mine = S.perms.filter(p => S.cur && p.sessionID === S.cur.id);
  permsEl.innerHTML = mine.map(p => {
    const what = (p.resources || []).map(r => typeof r === 'string' ? r : JSON.stringify(r)).join('\n');
    return `<div class="ag-perm"><div class="h">🔐 The agent wants to <b>${esc(ACTION[p.action] || p.action)}</b></div>
      ${what ? `<pre>${esc(what)}</pre>` : ''}${p.message ? `<div class="m">${esc(p.message)}</div>` : ''}
      <div class="ag-row"><button data-perm="${esc(p.id)}|reject">Deny</button><button data-perm="${esc(p.id)}|always">Always allow</button>
      <button data-perm="${esc(p.id)}|once" class="pri">Allow</button></div></div>`;
  }).join('');
}

// ---- rendering ----
const ICON = {bash: '⌨️', shell: '⌨️', read: '📖', write: '📝', edit: '✏️', multiedit: '✏️', patch: '✏️', apply_patch: '✏️',
  glob: '🔎', grep: '🔎', list: '📂', ls: '📂', webfetch: '🌐', websearch: '🌐', todowrite: '☑️', todoread: '☑️', task: '🧩'};
const VERB = {bash: 'Ran', shell: 'Ran', read: 'Read', write: 'Wrote', edit: 'Edited', multiedit: 'Edited', patch: 'Patched',
  apply_patch: 'Patched', glob: 'Searched files', grep: 'Searched', list: 'Listed', ls: 'Listed', webfetch: 'Fetched',
  websearch: 'Searched the web', todowrite: 'Updated plan', task: 'Ran sub-task'};
function toolLabel(name, input) {
  const n = String(name || '').toLowerCase();
  input = input || {};
  const target = input.command || input.filePath || input.file_path || input.path || input.pattern || input.url || input.query || input.description || '';
  return {icon: ICON[n] || '🔧', verb: VERB[n] || name || 'Tool', target: String(target).replace(S.cur?.location?.directory + '/', '')};
}
const contentText = c => (c || []).map(x => x.type === 'text' ? x.text : (x.uri || x.name || `[${x.type}]`)).join('\n');
function diffHTML(patch) {
  return `<pre class="ag-patch">${String(patch).split('\n').slice(0, 400).map(l => {
    const c = l.startsWith('+') && !l.startsWith('+++') ? 'add' : l.startsWith('-') && !l.startsWith('---') ? 'del' : l.startsWith('@@') ? 'hunk' : '';
    return `<span class="${c}">${esc(l)}</span>`;
  }).join('\n')}</pre>`;
}
function toolHTML(t) {
  const st = t.state || {};
  const status = st.status || 'running';
  const input = st.input || {};
  const {icon, verb, target} = toolLabel(t.name, input);
  const out = st.content ? contentText(st.content) : '';
  const meta = st.metadata || {};
  const err = st.error ? (st.error.message || JSON.stringify(st.error)) : '';
  const mark = {completed: '<span class="okm">✓</span>', error: '<span class="badm">✗</span>'}[status] || '<span class="ag-spin"></span>';
  let body = '';
  if (meta.diff) body += diffHTML(meta.diff);
  else if (input.content && /write/i.test(t.name)) body += `<pre>${esc(String(input.content).slice(0, 8000))}</pre>`;
  else if (Object.keys(input).length && !input.command) body += `<pre class="in">${esc(JSON.stringify(input, null, 2).slice(0, 4000))}</pre>`;
  if (out) body += `<pre class="out">${esc(out.slice(0, 12000))}${out.length > 12000 ? '\n… (cut)' : ''}</pre>`;
  if (err) body += `<div class="ag-bad">${esc(err)}</div>`;
  if (!body && t.rawInput) body = `<pre class="in">${esc(t.rawInput.slice(-2000))}</pre>`;
  return `<details class="ag-tool ${esc(status)}"${status === 'error' ? ' open' : ''}><summary>${mark}<span class="i">${icon}</span>
    <span class="v">${esc(verb)}</span><code>${esc(target.slice(0, 140))}</code></summary>${body || '<div class="ag-none">No output</div>'}</details>`;
}
function partsHTML(content, live) {
  let html = '', tools = [];
  const flush = () => { if (tools.length) { html += `<div class="ag-steps">${tools.join('')}</div>`; tools = []; } };
  content.forEach((p, i) => {
    if (p.type === 'tool') { tools.push(toolHTML(p)); return; }
    flush();
    if (p.type === 'text' && p.text) html += `<div class="ag-text">${md(p.text)}</div>`;
    if (p.type === 'reasoning' && p.text) {
      const going = live && i === content.length - 1;
      html += `<details class="ag-think"${going ? ' open' : ''}><summary>${going ? '<span class="ag-spin"></span> Thinking…' : '💭 Thought process'}</summary><div>${esc(p.text)}</div></details>`;
    }
  });
  flush();
  return html;
}
function msgHTML(m, live) {
  if (m.type === 'user') return `<div class="msg user ag-u"><div class="ag-ub">${esc(m.text)}</div></div>`;
  if (m.type === 'assistant') {
    const err = m.error ? `<div class="ag-bad">⚠ ${esc(m.error.message || JSON.stringify(m.error))}</div>` : '';
    const body = partsHTML(m.content || [], live) + err;
    return body ? `<div class="msg assistant ag-a">${body}</div>` : '';
  }
  if (m.type === 'shell') return `<div class="msg assistant ag-a"><div class="ag-steps">${toolHTML({name: 'shell',
    state: {status: 'completed', input: {command: m.command}, content: [{type: 'text', text: typeof m.output === 'string' ? m.output : JSON.stringify(m.output, null, 2)}]}})}</div></div>`;
  if (m.type === 'idle' && m.error) return `<div class="ag-bad">⚠ ${esc(m.error.message || JSON.stringify(m.error))}</div>`;
  return '';
}
const EXAMPLES = ['Create a Python script that pings every host on 192.168.1.0/24 and prints which are up',
                  'Make a small Flask page that shows this machine\'s GPU temperatures from nvidia-smi',
                  'Read this project and explain how it works, then suggest improvements'];
function render() {
  const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 140;
  const busy = !!(S.cur && S.busy.has(S.cur.id));
  $('.ag-stop', main).hidden = !busy;
  $('.ag-state', main).innerHTML = S.cur ? (busy ? '<span class="ag-dot"></span>Working' : '<span class="idle">●</span> Ready') : '';
  if (!S.cur) {
    $('.ag-title', main).innerHTML = '<b>Coding agent</b>';
    $('.ag-where', main).textContent = '';
    $('.ag-chg', main).hidden = true;
    thread.innerHTML = `<div class="ag-welcome"><div class="logo">🤖</div><h2>What should we build?</h2>
      <p>The agent works in a project folder on LLM-Machine using your local Qwen model. It can read and write files and
      run commands, and asks you before anything risky.</p>
      <div class="ag-ex">${EXAMPLES.map(x => `<button data-ex="${esc(x)}">${esc(x)}</button>`).join('')}</div>
      ${S.err ? `<div class="ag-bad">⚠ ${esc(S.err)}</div>` : ''}</div>`;
    permsEl.innerHTML = '';
    return;
  }
  const dir = S.cur.location && S.cur.location.directory || '';
  $('.ag-title', main).innerHTML = `<b>${esc(S.cur.title || 'New task')}</b><span class="ag-folder" title="${esc(dir)}">📁 ${esc(dir.replace(/^\/home\/[^/]+/, '~'))}</span>`;
  $('.ag-where', main).textContent = `📁 ${base(dir)}`;
  const live = [...S.live.values()].filter(m => !S.msgs.some(x => x.id === m.id));
  thread.innerHTML = S.msgs.map(m => msgHTML(m, false)).join('') + live.map(m => msgHTML(m, true)).join('') +
    (busy && !live.some(m => m.content.length) ? '<div class="ag-working"><span class="ag-spin"></span> Working…</div>' : '') +
    (S.err ? `<div class="ag-bad">⚠ ${esc(S.err)}</div>` : '') +
    (!S.msgs.length && !busy ? `<div class="ag-welcome small"><p>Tell the agent what to do in <b>${esc(base(dir))}</b>.</p></div>` : '');
  renderPerms();
  if (nearBottom || busy) scroller.scrollTop = scroller.scrollHeight;
}
function renderDiff() {
  const n = S.diff ? S.diff.length : 0;
  const b = $('.ag-chg', main);
  b.hidden = !n;
  b.innerHTML = `± ${n} file${n === 1 ? '' : 's'} changed`;
  b.classList.toggle('on', S.showDiff);
  diffEl.hidden = !(S.showDiff && n);
  if (diffEl.hidden) return;
  diffEl.innerHTML = `<div class="h"><b>Changes in this task</b><button data-a="diff">✕</button></div>` + S.diff.map(f =>
    `<details class="ag-file"><summary><span class="st ${esc(f.status)}">${esc((f.status || 'modified')[0].toUpperCase())}</span>
     <code>${esc(f.file)}</code><span class="n"><span class="add">+${f.additions || 0}</span> <span class="del">−${f.deletions || 0}</span></span></summary>
     ${diffHTML(f.patch || '')}</details>`).join('');
}
let rTimer = null;
const soon = () => { if (!rTimer) rTimer = setTimeout(() => { rTimer = null; render(); }, 80); };

// ---- live events ----
function liveMsg(d) {
  let m = S.live.get(d.assistantMessageID);
  if (!m) { m = {id: d.assistantMessageID, type: 'assistant', content: [], keys: new Map()}; S.live.set(m.id, m); }
  return m;
}
function livePart(m, key, make) {
  let p = m.keys.get(key);
  if (!p) { p = make(); m.keys.set(key, p); m.content.push(p); }
  return p;
}
async function finish(sid) {
  if (!S.busy.has(sid) && !(S.cur && S.cur.id === sid)) { refreshSessions(); return; }
  S.busy.delete(sid);
  if (S.cur && S.cur.id === sid) {
    await loadMessages();
    S.live.clear();
    try { S.cur = unwrap(await oc(sidPath(sid))) || S.cur; } catch {}
    render();
    loadDiff();
  }
  refreshSessions();
}
function onEvent(ev) {
  const t = ev.type, d = ev.data || {};
  const sid = d.sessionID;
  const mine = S.cur && sid === S.cur.id;
  switch (t) {
    case 'session.execution.started': S.busy.add(sid); renderList(); if (mine) soon(); break;
    case 'session.execution.succeeded': case 'session.execution.failed':
    case 'session.execution.interrupted': case 'session.idle':
      if (t === 'session.execution.failed' && mine && d.error) S.err = d.error.message || 'Run failed';
      finish(sid); break;
    case 'session.renamed': case 'session.created': case 'session.deleted': refreshSessions(); break;
    case 'permission.asked': S.perms = S.perms.filter(p => p.id !== d.id).concat([d]); if (mine) soon(); break;
    case 'permission.replied': S.perms = S.perms.filter(p => p.id !== d.requestID); if (mine) soon(); break;
    case 'session.inbox.delivered': if (mine) loadMessages().then(soon); break;
  }
  if (!mine || !d.assistantMessageID) return;
  const m = liveMsg(d);
  const tool = id => livePart(m, 'x' + id, () => ({type: 'tool', name: '', rawInput: '', state: {status: 'streaming'}}));
  switch (t) {
    case 'session.text.delta': livePart(m, 't' + d.ordinal, () => ({type: 'text', text: ''})).text += d.delta || ''; break;
    case 'session.text.ended': livePart(m, 't' + d.ordinal, () => ({type: 'text', text: ''})).text = d.text ?? ''; break;
    case 'session.reasoning.delta': livePart(m, 'r' + d.ordinal, () => ({type: 'reasoning', text: ''})).text += d.delta || ''; break;
    case 'session.reasoning.ended': livePart(m, 'r' + d.ordinal, () => ({type: 'reasoning', text: ''})).text = d.text ?? ''; break;
    case 'session.tool.input.started': tool(d.id).name = d.name; break;
    case 'session.tool.input.delta': tool(d.id).rawInput += d.delta || ''; break;
    case 'session.tool.called': { const p = tool(d.id); p.state = {status: 'running', input: d.input || {}}; break; }
    case 'session.tool.success': { const p = tool(d.id); p.state = {...p.state, status: 'completed', content: d.content, metadata: d.metadata}; loadDiff(); break; }
    case 'session.tool.failed': { const p = tool(d.id); p.state = {...p.state, status: 'error', error: d.error, content: d.content}; break; }
    case 'session.step.failed': m.error = d.error; break;
    default: return;
  }
  soon();
}

// The event stream is read with fetch so both named and unnamed SSE events work.
let streaming = false;
async function connect() {
  if (streaming) return;
  streaming = true;
  for (;;) {
    try {
      const {ticket} = await call('/api/agent/ticket', {method: 'POST'});
      const r = await fetch('/api/agent/events?t=' + encodeURIComponent(ticket));
      if (!r.ok || !r.body) throw new Error('event stream HTTP ' + r.status);
      const rd = r.body.getReader(), dec = new TextDecoder();
      let buf = '', name = '', data = [];
      for (;;) {
        const {value, done} = await rd.read();
        if (done) break;
        buf += dec.decode(value, {stream: true});
        let i;
        while ((i = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, i).replace(/\r$/, ''); buf = buf.slice(i + 1);
          if (line === '') {
            if (data.length) {
              try {
                let ev = JSON.parse(data.join('\n'));
                if (typeof ev === 'string') ev = JSON.parse(ev);
                if (!ev.type && name) ev = {type: name, data: ev};
                onEvent(ev);
              } catch {}
            }
            name = ''; data = [];
          } else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
          else if (line.startsWith('event:')) name = line.slice(6).trim();
        }
      }
    } catch (e) { console.warn('[agent] stream', e); }
    await new Promise(r => setTimeout(r, 3000));
    if (S.cur) { await loadMessages(); soon(); }
  }
}

// ---- clicks ----
function onClick(e) {
  const s = e.target.closest('[data-s]');
  if (s) return openSession(s.dataset.s);
  const x = e.target.closest('[data-ex]');
  if (x) { ta.value = x.dataset.ex; grow(); return S.cur ? ta.focus() : (S.pendingText = null, newTask()); }
  const a = e.target.closest('[data-a]');
  if (!a) return;
  ({new: newTask, stop, cancel: () => { modal.hidden = true; },
    diff: () => { S.showDiff = !S.showDiff; renderDiff(); }})[a.dataset.a]?.();
}
side.addEventListener('click', onClick);
main.addEventListener('click', onClick);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !modal.hidden) modal.hidden = true; });
// After a new task is made from the composer, send what was typed.
const _open = openSession;
openSession = async id => { await _open(id); if (S.pendingText) { const t = S.pendingText; S.pendingText = null; send(t); } };

if (location.hash === '#agent') setMode(true);
window.agentTab = {open: () => setMode(true), close: () => setMode(false)};
})();
