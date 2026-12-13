// Zip and document attachments in the 8080 chat (dash_unified_v1).
// The page's readAttachment() calls readArchive(f) for archives and documents: the file goes to
// /api/files/read (file_reader.py), which unpacks it in memory and returns one text listing of
// every text file inside. The page then attaches that text like any other file.
(() => {
'use strict';
const CONVERT = /\.(zip|tar|tgz|tbz2?|txz|tar\.(gz|bz2|xz)|gz|bz2|xz|pdf|docx|pptx|xlsx|xlsm|odt|ods|odp|epub|ipynb)$/i;

function dataURL(file) {
  return new Promise((ok, bad) => {
    const r = new FileReader();
    r.onload = () => ok(r.result);
    r.onerror = () => bad(r.error || new Error('Could not read ' + file.name));
    r.readAsDataURL(file);
  });
}

async function readArchive(f) {
  // api() is the page's helper: it sends the access key, throws on errors and returns parsed JSON.
  const j = await api('/api/files/read', {method: 'POST', body: JSON.stringify({name: f.name, data: await dataURL(f)})});
  const what = j.files > 1 ? ` (${j.included} of ${j.files} files read as text)` : '';
  if (!j.included && !String(j.text || '').trim()) throw new Error(`${f.name} has no readable text`);
  return {name: f.name + what, kind: 'text', text: j.text, truncated: !!j.truncated};
}
readArchive.handles = f => CONVERT.test(f.name);
window.readArchive = readArchive;

// Let the attach picker offer archives and documents if the input limits file types.
document.querySelectorAll('input[type=file][accept]').forEach(t => {
  t.accept += ',.zip,.tar,.tgz,.gz,.bz2,.xz,.pdf,.docx,.pptx,.xlsx,.odt,.ods,.odp,.epub,.ipynb';
});
})();
