// Diagrams and images in the 8080 chat (dash_unified_v1).
// Loaded after the page's main script; uses its globals (cur, live, lastLine, api, enc, esc, fmt,
// renderThread, openChat, showErr).
//
// How a diagram gets drawn:
//   1. fmt() runs the reply through normalizeFences(), then hands each fenced block to codeBlockHTML().
//   2. enhance() renders ```mermaid with Mermaid and ```svg as an <img> (scripts can't run there).
//   3. If that fails: local repairs (prose split off, label clean-up, SVG clean-up), then
//   4. the model is asked to repair it (/api/chats/{id}/diagram-fix, no thinking), and the repaired
//      code is saved in the chat (message.dfix), so it draws straight away next time.
(() => {
'use strict';

const MERMAID_LANGS = new Set(['mermaid', 'mmd', 'mermaidjs']);
const cache = new Map();          // kind + source -> {svg, prose} | {error} | {pending: Promise}
const fixing = new Map();         // hash -> Promise of a model repair
const fixTried = new Set();       // hashes already sent for repair in this page session
let mermaidReady = null;
let renderQueue = Promise.resolve();
let seq = 0;
const attr = s => esc(String(s ?? '')).replace(/"/g, '&quot;');
const unesc = s => s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const dark = () => matchMedia('(prefers-color-scheme: dark)').matches;

// Same 32-bit FNV-1a as chat_extras.fnv1a() on the server, over UTF-16 code units.
function fnv1a(s) {
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
  return h.toString(16).padStart(8, '0');
}

// Fixes fence layout before fmt() splits lines: an opening fence glued to the end of a sentence
// ("Here it is:```mermaid"), and diagram code written on the fence line ("```mermaid flowchart TD").
window.normalizeFences = function (src) {
  return String(src)
    .replace(/([^\n`])[ \t]*```(mermaid|mmd|svg)\b/gi, '$1\n```$2')
    .replace(/^([ \t]*)```(mermaid|mmd)[ \t]+(\S.*)$/gim, '$1```$2\n$1$3')
    .replace(/^([ \t]*)```svg[ \t]+(<.*)$/gim, '$1```svg\n$1$2');
};

// fmt() hands every fenced block here. `code` is already HTML-escaped.
window.codeBlockHTML = function (lang, code, closed) {
  lang = String(lang || '').split(/\s+/)[0];
  const raw = unesc(code);
  const isSvg = lang === 'svg' || ((lang === 'xml' || lang === 'html' || lang === '') && /^\s*<svg[\s>]/i.test(raw) && /<\/svg>\s*$/i.test(raw));
  const kind = isSvg ? 'svg' : MERMAID_LANGS.has(lang) ? 'mermaid' : null;
  if (!kind) return `<pre><code>${code}</code></pre>`;
  // A finished SVG is complete even when the model forgot the closing ``` fence.
  if (kind === 'svg' && /<\/svg>\s*$/i.test(raw)) closed = true;
  if (!closed) {
    // Still streaming, or the reply ended without the closing fence: enhance() renders it once the reply is done.
    return `<div class="dgm drawing" data-kind="${kind}" data-open="1"><div class="dgm-out"><div class="dgm-wait"><span class="pulse"></span>Drawing diagram…</div></div>` +
      `<div class="dgm-bar"><button data-dgm="code">Code</button><button data-dgm="svg">⬇ SVG</button>` +
      `<button data-dgm="png">⬇ PNG</button><button data-dgm="open">⤢ Open</button></div>` +
      `<pre class="dgm-src"><code>${code}</code></pre></div>`;
  }
  return `<div class="dgm" data-kind="${kind}"><div class="dgm-out"></div>` +
    `<div class="dgm-bar"><button data-dgm="code">Code</button><button data-dgm="svg">⬇ SVG</button>` +
    `<button data-dgm="png">⬇ PNG</button><button data-dgm="open">⤢ Open</button></div>` +
    `<pre class="dgm-src" hidden><code>${code}</code></pre></div>`;
};

// ---- rendering ----

function loadMermaid() {
  if (mermaidReady) return mermaidReady;
  mermaidReady = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = '/static/mermaid.min.js';
    s.onload = () => {
      try {
        // htmlLabels off: labels become SVG text, so PNG export works (HTML labels taint the canvas).
        mermaid.initialize({startOnLoad: false, securityLevel: 'strict', theme: dark() ? 'dark' : 'neutral',
                            htmlLabels: false, flowchart: {htmlLabels: false},
                            fontFamily: 'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif'});
        resolve(window.mermaid);
      } catch (e) { reject(e); }
    };
    s.onerror = () => { mermaidReady = null; reject(new Error('Could not load /static/mermaid.min.js')); };
    document.head.appendChild(s);
  });
  return mermaidReady;
}

function svgToImg(src) {
  // An SVG shown through <img> can't run scripts or reach the page, so the model's SVG is safe to show.
  let s = src.trim();
  if (!/xmlns=["']http:\/\/www\.w3\.org\/2000\/svg["']/.test(s)) s = s.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
  return s;
}

async function renderSource(kind, src) {
  const k = kind + '\u0000' + src;
  const hit = cache.get(k);
  if (hit) return hit.pending || hit;
  const p = (async () => {
    try {
      if (kind === 'svg') {
        const bad = s => {
          const err = new DOMParser().parseFromString(s, 'image/svg+xml').querySelector('parsererror');
          return err ? err.textContent.trim().replace(/^This page contains the following errors:/, '').split('\n')[0].slice(0, 160) : null;
        };
        const s = svgToImg(src);
        const why = bad(s);
        if (!why) return {svg: s};
        const fix = repairSvg(src);               // text after </svg>, stray & entities, missing </svg>
        if (fix && !bad(svgToImg(fix.code))) return {svg: svgToImg(fix.code), prose: fix.prose, repaired: true};
        throw new Error('The SVG is not valid: ' + why);
      }
      const m = await loadMermaid();
      const draw = code => {            // one render at a time: Mermaid isn't safe to run concurrently
        const run = async () => {
          const id = 'dgm' + (++seq);
          try {
            return (await m.render(id, code)).svg;
          } finally {
            document.getElementById(id)?.remove();      // mermaid leaves a scratch element on errors
            document.getElementById('d' + id)?.remove();
          }
        };
        const p = renderQueue.then(run, run);
        renderQueue = p.catch(() => {});
        return p;
      };
      try {
        return {svg: await draw(src)};
      } catch (e) {
        // Local models often run their explanation into the diagram, or break label quoting.
        // Try: prose split off, labels cleaned up, then both. First one that draws wins.
        const tries = [], seen = new Set([src]);
        const add = (code, prose) => { if (code && !seen.has(code)) { seen.add(code); tries.push({code, prose}); } };
        const p1 = splitProse(src);
        if (p1) { add(p1.code, p1.prose); add(sanitizeMermaid(p1.code), p1.prose); }
        const s1 = sanitizeMermaid(src);
        if (s1) { const p2 = splitProse(s1); if (p2) add(p2.code, p2.prose); }
        add(s1, '');
        for (const t of tries) {
          try { return {svg: await draw(t.code), prose: t.prose, repaired: true}; } catch {}
        }
        throw e;
      }
    } catch (e) {
      return {error: String(e?.message || e).split('\n').slice(0, 4).join('\n').slice(0, 400)};
    }
  })();
  cache.set(k, {pending: p});
  const r = await p;
  cache.set(k, r);
  return r;
}

// Finds where explanation text starts inside a mermaid block: after a closing ] ) } or quote on a
// line ("...panel"]The diamond node is..."), or a plain sentence line with no diagram syntax.
const PROSE_START = /^\s*[A-Z][A-Za-z']*(?:[ ,]+\S+){2,}/;
const SENTENCE = /^\s*[A-Z][A-Za-z']*(?:[ ,]+[A-Za-z0-9',.%-]+){3,}[.!?:]?\s*$/;
const SYNTAX = /-->|---|==>|-\.|->>|\||\[|\]|\{|\}|\(|\)|"|:|;|=/;
const MD_LINE = /^\s*(?:#{1,4}\s|\*\*\S|[-*]\s+\*\*|\d+\.\s+\*\*|>\s)/;      // markdown heading, bold, bold list item
const MD_GLUED = /^(.*?\S)\s?((?:[-*]|\d+\.)\s+\*\*\S.*|\*\*[A-Z].*)$/;       // "...defends- **Byte preservation**"
const ID_GLUED = /^(.*(?:-->|---|->>|-->>|==>|-\.->)\s*(?:\|[^|]*\|\s*)?[A-Za-z_][\w]*?[a-z0-9_])([A-Z][a-z']+(?:[ ,]+\S+){2,}.*)$/;  // "mat --> fsThe CLI and..."
function splitProse(src) {
  const lines = src.split('\n');
  for (let i = 1; i < lines.length; i++) {
    const l = lines[i];
    if (MD_LINE.test(l)) return {code: lines.slice(0, i).join('\n'), prose: lines.slice(i).join('\n').trim()};
    let m = l.match(MD_GLUED) || l.match(ID_GLUED);
    if (m && !/-->|->>|==>/.test(m[2])) {
      return {code: [...lines.slice(0, i), m[1]].join('\n'), prose: [m[2].trim(), ...lines.slice(i + 1)].join('\n').trim()};
    }
    for (let k = 0; k < l.length; k++) {
      if (!'])}"'.includes(l[k])) continue;
      const rest = l.slice(k + 1);
      if (PROSE_START.test(rest) && !SYNTAX.test(rest)) {
        return {code: [...lines.slice(0, i), l.slice(0, k + 1)].join('\n'),
                prose: [rest.trim(), ...lines.slice(i + 1)].join('\n').trim()};
      }
    }
    if (SENTENCE.test(l) && !SYNTAX.test(l)) {
      return {code: lines.slice(0, i).join('\n'), prose: lines.slice(i).join('\n').trim()};
    }
  }
  return null;
}

// Repairs common flowchart mistakes from local models: run-on statements, doubled or stray quotes,
// unclosed labels, and < > ( ) inside labels. Only used after a diagram fails to draw.
const EDGE = /(\s*(?:<?-{2,3}>|<?-{3}|-\.+->|<?={2,3}>|--[xo]|-{2,3}\s*\|[^|]*\|\s*>?)\s*(?:\|[^|]*\|)?\s*)/;
const CLOSE = {'[': ']', '(': ')', '{': '}'};
function fixLabel(t) {
  return t.replace(/"/g, '#quot;').replace(/</g, '#60;').replace(/>/g, '#62;');
}
function fixNode(seg) {
  // ID + opening shape + quoted label (closing quote/bracket may be missing)
  let m = seg.match(/^(\s*[\w.-]+\s*)([\[\(\{]{1,2}[\/\\]?)\s*"+([\s\S]*?)"*\s*([\/\\]?[\]\)\}]{1,2})?(\s*:::\w+)?\s*$/);
  if (m && !/"\s*[\]\)\}]/.test(m[3])) {      // a closed label followed by text is prose, not a label
    const open = m[2], close = m[4] || open.split('').reverse().map(c => CLOSE[c] || c).join('');
    return `${m[1]}${open}"${fixLabel(m[3].replace(/"+$/, ''))}"${close}${m[5] || ''}`;
  }
  // ID + unquoted label holding characters mermaid can't take unquoted
  m = seg.match(/^(\s*[\w.-]+\s*)\[([^"\]].*)\]\s*$/);
  if (m && /[()<>{}\[\]"]/.test(m[2])) return `${m[1]}["${fixLabel(m[2])}"]`;
  return seg;
}
function sanitizeMermaid(src) {
  const lines = src.split('\n');
  if (!/^\s*(flowchart|graph)\b/i.test(lines[0] || '')) return null;
  // Two statements on one line: a node end followed by spaces and the next "ID -->" or "ID[".
  const body = lines.slice(1).join('\n')
    .replace(/(["\]\)\}])[ \t]{2,}(?=[A-Za-z_][\w.-]*\s*(?:<?-{2,3}|-\.|={2,3}|[\[\(\{]))/g, '$1\n')
    .replace(/""+/g, '"');
  const out = body.split('\n').map(line => {
    if (/^\s*(subgraph|end|classDef|class|style|linkStyle|click|direction|%%)\b/.test(line) || !line.trim()) return line;
    return line.split(EDGE).map((seg, i) => i % 2 ? seg : fixNode(seg)).join('');
  });
  const fixed = [lines[0], ...out].join('\n');
  return fixed === src ? null : fixed;
}

// Repairs an SVG block from a local model: keeps the first <svg>...</svg>, moves any text before or
// after it out as prose, escapes stray & and HTML-only entities, and closes a missing </svg>.
const XML_ENT = {nbsp: 160, mdash: 8212, ndash: 8211, deg: 176, plusmn: 177, times: 215, micro: 181,
                 middot: 183, Omega: 937, ohm: 8486, mu: 956, larr: 8592, rarr: 8594, uarr: 8593, darr: 8595, hellip: 8230};
function repairSvg(src) {
  const a = src.search(/<svg[\s>]/i);
  if (a < 0) return null;
  const e = src.slice(a).search(/<\/svg\s*>/i);
  let code = e < 0 ? src.slice(a) : src.slice(a, a + e) + '</svg>';
  const after = e < 0 ? '' : src.slice(a + e).replace(/^<\/svg\s*>/i, '');
  if (e < 0) code += '\n</svg>';
  code = code.replace(/&([A-Za-z]+);/g, (m, n) => ['amp', 'lt', 'gt', 'quot', 'apos'].includes(n) ? m
                       : XML_ENT[n] ? `&#${XML_ENT[n]};` : `&amp;${n};`)
             .replace(/&(?!(?:[A-Za-z]+|#\d+|#x[0-9A-Fa-f]+);)/g, '&amp;');
  const strip = t => t.replace(/<\?xml[^>]*\?>|<!DOCTYPE[^>]*>|<!--[\s\S]*?-->/gi, '').replace(/<\/?[A-Za-z][^>]*>/g, '').trim();
  const prose = [strip(src.slice(0, a)), strip(after)].filter(Boolean).join('\n');
  return code === src.trim() && !prose ? null : {code, prose};
}

function fill(el, r) {
  const out = el.querySelector('.dgm-out');
  el.classList.remove('busy');
  if (r.error) {
    el.classList.add('failed');
    out.innerHTML = `<div class="dgm-err">⚠ This diagram didn't render: ${esc(r.error)}` +
      (r.fixNote ? `\n${esc(r.fixNote)}` : '') + ` <button data-dgm="fix">Try repairing again</button></div>`;
    el.querySelector('.dgm-src').hidden = false;
    return;
  }
  el.dataset.svg = '1';
  if (el.dataset.kind === 'svg') {
    out.innerHTML = `<img alt="Diagram" src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(r.svg)}">`;
  } else {
    out.innerHTML = r.svg;            // mermaid output, sanitized by mermaid (securityLevel strict)
  }
  // Text that was split off the diagram, shown with the page's own Markdown formatting (it escapes HTML).
  if (r.prose) out.insertAdjacentHTML('afterend', `<div class="dgm-note">${typeof fmt === 'function' ? fmt(r.prose) : esc(r.prose).replace(/\n/g, '<br>')}</div>`);
}

// True while this element's message is the reply still being written.
function streaming(el) {
  const msg = el.closest('.msg');
  return !!(live && cur && live.cid === cur.id && msg && msg === thread.lastElementChild && cur.messages.at(-1)?.pending);
}

// Index of the message an element belongs to (each message is one .msg in #thread).
function msgIndex(el) {
  const msg = el.closest('.msg');
  return msg ? [...thread.querySelectorAll(':scope > .msg')].indexOf(msg) : -1;
}

// The newest saved repair for this code, following repair-of-a-repair links.
function savedFix(mi, kind, src) {
  const map = cur?.messages?.[mi]?.dfix;
  let code = src;
  for (let hop = 0; map && hop < 3; hop++) {
    const next = map[fnv1a(kind + '\u0000' + code)];
    if (!next) break;
    code = next;
  }
  return code;
}

async function modelRepair(el, kind, src, error, mi) {
  const chat = cur;
  if (!chat || mi < 0) return null;
  const h = fnv1a(kind + '\u0000' + src);
  if (!fixing.has(h)) {
    fixTried.add(h);
    fixing.set(h, api(`/api/chats/${enc(chat.id)}/diagram-fix`, {method: 'POST',
      body: JSON.stringify({mi, kind, code: src, error})}).finally(() => setTimeout(() => fixing.delete(h), 1000)));
  }
  const j = await fixing.get(h);
  const m = chat.messages[mi];
  if (m && j?.code) (m.dfix ||= {})[j.key || h] = j.code;
  return j?.code || null;
}

async function drawWithRepair(el, kind, src, force) {
  const mi = msgIndex(el);
  let code = savedFix(mi, kind, src);
  let r = await renderSource(kind, code);
  // Up to two model repairs, each told the renderer's error for the code it gets.
  for (let n = 0; r.error && n < 2; n++) {
    const h = fnv1a(kind + '\u0000' + code);
    if (!force && fixTried.has(h) && !fixing.has(h)) break;
    if (!el.isConnected || streaming(el)) return;
    el.querySelector('.dgm-out').innerHTML = '<div class="dgm-wait"><span class="pulse"></span>Repairing the diagram with the model…</div>';
    let fixed;
    try {
      fixed = await modelRepair(el, kind, code, r.error, mi);
    } catch (e) {
      r = {...r, fixNote: `The model couldn't repair it: ${e.message || e}`};
      break;
    }
    if (!fixed) break;
    code = fixed;
    const r2 = await renderSource(kind, code);
    r = r2.error ? {...r2, fixNote: 'The model tried to repair it, but its version failed too.'} : r2;
  }
  if (el.isConnected) fill(el, r);
}

function enhance(root) {
  root.querySelectorAll('.dgm[data-kind]:not([data-done])').forEach(el => {
    if (el.dataset.open) {
      if (streaming(el)) return;
      el.classList.remove('drawing');
      el.querySelector('.dgm-src').hidden = true;
    }
    el.dataset.done = '1';
    const kind = el.dataset.kind, src = el.querySelector('.dgm-src').textContent;
    const code = savedFix(msgIndex(el), kind, src);
    const hit = cache.get(kind + '\u0000' + code);
    if (hit && !hit.pending && !hit.error) { fill(el, hit); return; }
    el.classList.add('busy');
    el.querySelector('.dgm-out').innerHTML = '<div class="dgm-wait"><span class="pulse"></span>Rendering diagram…</div>';
    drawWithRepair(el, kind, src, false);
  });
}

const thread = document.getElementById('thread');
new MutationObserver(() => enhance(thread)).observe(thread, {childList: true, subtree: true});

// ---- diagram buttons ----

function diagramSvg(el) {
  const kind = el.dataset.kind, src = el.querySelector('.dgm-src').textContent;
  const r = cache.get(kind + '\u0000' + savedFix(msgIndex(el), kind, src));
  return r && r.svg ? r.svg : null;
}

function download(blob, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

function svgBlob(svg) {
  let s = svg;
  if (!/xmlns=/.test(s)) s = s.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
  return new Blob([s], {type: 'image/svg+xml'});
}

// Gives the SVG explicit pixel width/height (from its viewBox) so exports aren't 300×150.
function sized(svg) {
  const vb = svg.match(/viewBox=["']\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)/i);
  if (!vb) return {text: svgBlobText(svg), w: 800, h: 600};
  const w = Math.ceil(+vb[1]), h = Math.ceil(+vb[2]);
  const text = svgBlobText(svg).replace(/<svg\b([^>]*)>/i, (m, at) =>
    `<svg${at.replace(/\s(width|height)=["'][^"']*["']/gi, '').replace(/\sstyle=["'][^"']*["']/i, '')} width="${w}" height="${h}">`);
  return {text, w, h};
}

function toPng(svg) {
  const sz = sized(svg);
  return new Promise((resolve, reject) => {
    const im = new Image();
    im.onload = () => {
      const scale = 2;
      const w = sz.w, h = sz.h;
      const c = document.createElement('canvas');
      c.width = w * scale; c.height = h * scale;
      const x = c.getContext('2d');
      x.fillStyle = getComputedStyle(document.body).backgroundColor || '#fff';
      x.fillRect(0, 0, c.width, c.height);
      x.drawImage(im, 0, 0, c.width, c.height);
      c.toBlob(b => b ? resolve(b) : reject(new Error('PNG export failed')), 'image/png');
    };
    im.onerror = () => reject(new Error('PNG export failed'));
    im.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(sz.text);
  });
}
const svgBlobText = svg => /xmlns=/.test(svg) ? svg : svg.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');

thread.addEventListener('click', e => {
  const b = e.target.closest('[data-dgm]');
  if (!b) return;
  const el = b.closest('.dgm');
  const what = b.dataset.dgm;
  if (what === 'code') {
    const pre = el.querySelector('.dgm-src');
    pre.hidden = !pre.hidden;
    b.classList.toggle('on', !pre.hidden);
    return;
  }
  if (what === 'fix') {
    el.classList.remove('failed');
    el.querySelector('.dgm-src').hidden = true;
    el.querySelector('.dgm-note')?.remove();
    el.querySelector('.dgm-out').innerHTML = '<div class="dgm-wait"><span class="pulse"></span>Repairing…</div>';
    drawWithRepair(el, el.dataset.kind, el.querySelector('.dgm-src').textContent, true);
    return;
  }
  const svg = diagramSvg(el);
  if (!svg) return;
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
  if (what === 'svg') download(new Blob([sized(svg).text], {type: 'image/svg+xml'}), `diagram-${stamp}.svg`);
  if (what === 'png') toPng(svg).then(bl => download(bl, `diagram-${stamp}.png`)).catch(showErr);
  if (what === 'open') window.open(URL.createObjectURL(svgBlob(svg)), '_blank', 'noopener');
});

// ---- images made by the model ----

const imgSrc = g => '/api/imagine/img/' + encodeURIComponent(g.name);
const hqRunning = new Set();      // "cid:mi:gi"

function imgHTML(g, mi, gi) {
  const src = imgSrc(g), hq = g.kind === 'hq';
  const label = hq ? '⭐ HQ · SDXL on P100s' : 'Preview · iGPU';
  const run = cur && hqRunning.has(`${cur.id}:${mi}:${gi}`);
  const btn = hq || g.hq ? ''
    : run ? '<button disabled>⭐ Rendering HQ…</button>'
    : `<button class="hqb" data-hq="${mi}:${gi}" title="Redraw with SDXL on the P100s (pauses chat about 2 minutes)">⭐ HQ</button>`;
  return `<figure class="gimg${hq ? ' hq' : ''}"><a href="${attr(src)}" target="_blank" rel="noopener">` +
    `<img src="${attr(src)}" alt="${attr(g.prompt)}" title="${attr(g.prompt)}" width="${+g.w || 512}" height="${+g.h || 512}" loading="lazy"></a>` +
    `<figcaption>${label} · ${+g.w}×${+g.h} · ${+g.secs || 0}s ${btn}` +
    `<a href="${attr(src)}" download="${attr(g.name)}"><button>⬇ Save</button></a></figcaption></figure>`;
}

window.imagesHTML = function (m, i) {
  if (!m.images?.length) return '';
  return `<div class="gimgs">${m.images.map((g, gi) => imgHTML(g, i, gi)).join('')}</div>`;
};

function hqInit(g) {          // the preview, resized and cropped to the SDXL size, as the starting image
  const S = {square: [1024, 1024], portrait: [832, 1216], landscape: [1216, 832]}[g.shape] || [1024, 1024];
  return new Promise((resolve, reject) => {
    const im = new Image();
    im.onload = () => {
      const c = document.createElement('canvas');
      c.width = S[0]; c.height = S[1];
      const x = c.getContext('2d'), r = Math.max(S[0] / im.width, S[1] / im.height);
      x.imageSmoothingQuality = 'high';
      x.drawImage(im, (S[0] - im.width * r) / 2, (S[1] - im.height * r) / 2, im.width * r, im.height * r);
      resolve(c.toDataURL('image/png'));
    };
    im.onerror = () => reject(new Error('Could not load the preview'));
    im.src = imgSrc(g);
  });
}

async function makeHQ(mi, gi) {
  const chat = cur, g = chat?.messages[mi]?.images?.[gi];
  const k = `${chat.id}:${mi}:${gi}`;
  if (!g || hqRunning.has(k)) return;
  hqRunning.add(k);
  renderThread();
  watchSwap();
  try {
    await api(`/api/chats/${enc(chat.id)}/hq`, {method: 'POST',
      body: JSON.stringify({mi, gi, init_image: await hqInit(g)})});
  } catch (e) {
    showErr(e);
  } finally {
    hqRunning.delete(k);
    if (cur && cur.id === chat.id) await openChat(chat.id, true).catch(() => renderThread());
  }
}

thread.addEventListener('click', e => {
  const b = e.target.closest('[data-hq]');
  if (!b || !cur) return;
  const [mi, gi] = b.dataset.hq.split(':').map(Number);
  makeHQ(mi, gi);
});

// While the P100s are swapped over to SDXL, show where the swap is in the status line.
const SWAP_TEXT = {switching: 'GPUs switching to image mode', image: 'Rendering HQ on the P100s · chat paused',
                   loading: 'Chat model reloading'};
let swapTimer = null, swapSeen = false;
function watchSwap() {
  if (swapTimer) return;
  swapSeen = false;
  swapTimer = setInterval(async () => {
    let mode = 'llm';
    try { mode = (await (await fetch('/api/imagine/status')).json()).mode; } catch {}
    // showGen() redraws the status line every 250 ms from lastLine, so the swap state goes there.
    if (SWAP_TEXT[mode]) {
      swapSeen = true;
      if (cur) lastLine = {cid: cur.id, text: `⏳ ${SWAP_TEXT[mode]}…`};
    } else if (!hqRunning.size) {
      clearInterval(swapTimer); swapTimer = null;
      if (swapSeen && cur) lastLine = {cid: cur.id, text: '✅ Chat model is back up'};
    }
  }, 3000);
}

if (typeof cur !== 'undefined' && cur) renderThread();
})();
