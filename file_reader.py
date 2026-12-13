"""Zip and document reading for the 8080 chat (added by dash_files_v1).

The page sends an attached file here before its own attach code sees it. Archives are opened in
memory (nothing is written to disk), documents are turned into text, and the page attaches the
result as one plain-text file, so the model reads it like any other attachment.

Handles: .zip .tar .tar.gz/.tgz .tar.bz2 .tar.xz .gz .bz2 .xz (nested one level), .pdf (pdftotext,
or pypdf if installed), .docx .pptx .xlsx .odt .ods .odp .epub .ipynb, and any text/code file.
Images and other binaries are listed by name but not included.

Settings (environment, e.g. the llm-dashboard.service drop-in):
  FILES_MAX_CHARS    text sent to the model per upload, default 240000 (~60-70k tokens)
  FILES_MAX_UPLOAD   largest upload in MB, default 64
"""
import asyncio
import base64
import bz2
import gzip
import io
import json
import lzma
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static" / "files"
STATIC_FILES = {"file_reader.js": "text/javascript"}

MAX_CHARS = int(os.environ.get("FILES_MAX_CHARS", "240000"))
MAX_UPLOAD = int(os.environ.get("FILES_MAX_UPLOAD", "64")) * 1024 * 1024
MAX_MEMBER = 25 * 1024 * 1024        # largest single file read out of an archive
MAX_UNPACKED = 400 * 1024 * 1024     # total bytes unpacked per upload (zip-bomb guard)
MAX_ENTRIES = 5000
MAX_DEPTH = 2                        # an archive inside an archive is opened; deeper ones are listed

SKIP_DIRS = {".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
             ".pytest_cache", ".idea", ".vscode", "__MACOSX", ".next", ".gradle", ".cache"}
SKIP_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
BINARY_EXT = {
    "png", "jpg", "jpeg", "gif", "bmp", "webp", "ico", "icns", "tif", "tiff", "psd", "heic", "avif",
    "mp3", "wav", "flac", "ogg", "m4a", "aac", "mp4", "mkv", "mov", "avi", "webm",
    "exe", "dll", "so", "dylib", "o", "a", "lib", "obj", "bin", "elf", "hex", "class", "jar", "war", "pyc", "pyo",
    "whl", "deb", "rpm", "dmg", "iso", "img", "msi", "apk", "7z", "rar",
    "ttf", "otf", "woff", "woff2", "eot", "gguf", "safetensors", "pt", "pth", "ckpt", "onnx", "npy", "npz",
    "pkl", "sqlite", "db", "parquet", "doc", "xls", "ppt", "stl", "step", "stp", "3mf", "glb", "fbx",
}
ARCHIVE_RE = re.compile(r"\.(zip|tar|tgz|tbz2?|txz|tar\.(gz|bz2|xz)|gz|bz2|xz)$", re.I)
DOC_EXT = {"pdf", "docx", "pptx", "xlsx", "xlsm", "odt", "ods", "odp", "epub", "ipynb"}
README_RE = re.compile(r"(^|/)(readme|license|changelog)[^/]*$", re.I)

D = {}            # app.py's globals (require_key)


def setup(app_globals):
    D.update(app_globals)
    app = app_globals["app"]
    app.add_api_route("/static/files/{name}", static_file, methods=["GET"])
    app.add_api_route("/api/files/info", info, methods=["GET"])
    app.add_api_route("/api/files/read", read_upload, methods=["POST"])


async def static_file(name: str):
    if name not in STATIC_FILES or not (STATIC_DIR / name).is_file():
        raise HTTPException(404)
    return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name], headers={"Cache-Control": "no-cache"})


async def info():
    return {"max_chars": MAX_CHARS, "max_upload": MAX_UPLOAD, "pdf": bool(shutil.which("pdftotext")) or _has_pypdf()}


async def read_upload(req: Request):
    """Body: {name, data (base64)}. Returns {name, text, files, included, skipped, truncated}."""
    fn = D.get("require_key")
    if fn:
        fn(req)
    b = await req.json()
    name = posixpath.basename(str(b.get("name") or "upload").replace("\\", "/"))[:200] or "upload"
    try:
        data = base64.b64decode(re.sub(r"^data:[^,]*,", "", str(b.get("data", ""))), validate=False)
    except Exception:
        raise HTTPException(400, "file data isn't valid base64")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"{name} is over the {MAX_UPLOAD // 1048576} MB upload limit")
    return await asyncio.to_thread(read_file, name, data)


# ---------------------------------------------------------------- reading

class Budget:
    def __init__(self, max_chars=MAX_CHARS):
        self.unpacked = 0
        self.entries = 0
        self.chars = 0                   # text collected so far
        self.max_chars = max_chars


def _ext(path):
    p = path.lower()
    for double in ("tar.gz", "tar.bz2", "tar.xz"):
        if p.endswith("." + double):
            return double
    return p.rsplit(".", 1)[-1] if "." in posixpath.basename(p) else ""


def _skip_path(path):
    parts = path.split("/")
    return any(x in SKIP_DIRS for x in parts[:-1]) or parts[-1] in SKIP_FILES or parts[-1].startswith("._")


def _size(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KB" if n < 1048576 else f"{n / 1048576:.1f} MB"


def as_text(data: bytes):
    """Decoded text, or None if it looks binary."""
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    head = data[:8192]
    if b"\x00" in head:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    t = data.decode("utf-8", errors="replace")
    if t.count("�") > max(8, len(t) // 50):
        t = data.decode("latin-1")
        ctrl = sum(1 for c in t[:8192] if ord(c) < 32 and c not in "\r\n\t\f")
        if ctrl > len(t[:8192]) // 20:
            return None
    return t


def _xml_text(xml: bytes, para_tags=("p", "h", "tr", "br", "tab")):
    """All text in an XML part, with line breaks at paragraphs."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ""
    out = []

    def walk(el):
        tag = el.tag.rsplit("}", 1)[-1]
        if el.text and tag != "instrText":
            out.append(el.text)
        for ch in el:
            walk(ch)
            if ch.tail:
                out.append(ch.tail)
        if tag in para_tags:
            out.append("\t" if tag == "tab" else "\n")
    walk(root)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def _office(data: bytes, ext: str):
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()

    def rd(n):
        i = z.getinfo(n)
        if i.file_size > MAX_MEMBER:
            raise ValueError("part too large")
        return z.read(n)

    if ext == "docx":
        parts = ["word/document.xml"] + sorted(n for n in names if re.match(r"word/(footnotes|endnotes)\.xml$", n))
        return "\n\n".join(_xml_text(rd(n)) for n in parts if n in names)
    if ext == "pptx":
        key = lambda n: int(re.search(r"(\d+)", posixpath.basename(n)).group(1))
        slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=key)
        notes = {key(n): n for n in names if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)}
        out = []
        for n in slides:
            s = f"[Slide {key(n)}]\n" + _xml_text(rd(n), ("p",))
            if key(n) in notes:
                s += "\nNotes: " + _xml_text(rd(notes[key(n)]), ("p",))
            out.append(s)
        return "\n\n".join(out)
    if ext in ("xlsx", "xlsm"):
        try:
            import openpyxl  # optional
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            out = []
            for ws in wb.worksheets:
                rows = []
                for r in ws.iter_rows(values_only=True):
                    if any(v is not None for v in r):
                        rows.append("\t".join("" if v is None else str(v) for v in r))
                    if len(rows) >= 5000:
                        rows.append("... (more rows not shown)")
                        break
                out.append(f"[Sheet {ws.title}]\n" + "\n".join(rows))
            return "\n\n".join(out)
        except ImportError:
            pass
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(rd("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        out = []
        for n in sheets:
            root = ET.fromstring(rd(n))
            rows = []
            for row in root.iter():
                if not row.tag.endswith("}row"):
                    continue
                cells = []
                for c in row:
                    if not c.tag.endswith("}c"):
                        continue
                    v = next((x.text for x in c if x.tag.endswith("}v")), None)
                    if v is None:
                        v = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
                    elif c.get("t") == "s":
                        try:
                            v = shared[int(v)]
                        except (ValueError, IndexError):
                            pass
                    cells.append(v or "")
                if any(cells):
                    rows.append("\t".join(cells))
            out.append(f"[{posixpath.basename(n)[:-4]}]\n" + "\n".join(rows))
        return "\n\n".join(out)
    if ext in ("odt", "ods", "odp"):
        return _xml_text(rd("content.xml"), ("p", "h", "table-row", "line-break", "tab"))
    if ext == "epub":
        docs = sorted(n for n in names if re.search(r"\.x?html?$", n, re.I))
        return "\n\n".join(re.sub(r"\n{3,}", "\n\n", re.sub(r"<[^>]+>", "", re.sub(
            r"</(p|div|h\d|li|br)>", "\n", rd(n).decode("utf-8", "replace"), flags=re.I))).strip() for n in docs)
    raise ValueError("unknown document type")


def _has_pypdf():
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return False


def _pdf(data: bytes):
    if shutil.which("pdftotext"):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(data)
            f.flush()
            r = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", f.name, "-"],
                               capture_output=True, timeout=120)
        if r.returncode == 0:
            return r.stdout.decode("utf-8", "replace")
    try:
        import pypdf
    except ImportError:
        raise ValueError("no PDF reader on the server (sudo apt install poppler-utils)")
    rd = pypdf.PdfReader(io.BytesIO(data))
    return "\n\n".join(f"[Page {i + 1}]\n{(p.extract_text() or '').strip()}" for i, p in enumerate(rd.pages))


def _ipynb(data: bytes):
    nb = json.loads(data.decode("utf-8", "replace"))
    out = []
    for c in nb.get("cells", []):
        src = c.get("source", "")
        src = "".join(src) if isinstance(src, list) else str(src)
        out.append(f"[{c.get('cell_type', 'cell')}]\n{src}")
    return "\n\n".join(out)


def _document(data: bytes, ext: str):
    if ext == "pdf":
        t = _pdf(data)
        if not t.strip():
            raise ValueError("no text layer (scanned PDF?)")
        return t
    if ext == "ipynb":
        return _ipynb(data)
    return _office(data, ext)


def _members(data: bytes, ext: str, budget: Budget):
    """Yields (path, size, read()) for each file in an archive."""
    if ext == "zip":
        z = zipfile.ZipFile(io.BytesIO(data))
        for i in z.infolist():
            if i.is_dir():
                continue
            name = i.filename
            if not (i.flag_bits & 0x800):          # not marked UTF-8: try the usual Windows code page
                try:
                    name = name.encode("cp437").decode("utf-8")
                except (UnicodeError, ValueError):
                    pass
            yield name, i.file_size, (lambda i=i: z.read(i)), bool(i.flag_bits & 0x1)
        return
    if ext in ("tar", "tgz", "tar.gz", "tbz", "tbz2", "tar.bz2", "txz", "tar.xz"):
        t = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        for m in t:
            if m.isfile():
                yield m.name, m.size, (lambda m=m: t.extractfile(m).read()), False
        return
    raise ValueError("not an archive")


def _decompress_single(data: bytes, ext: str):
    op = {"gz": gzip.GzipFile, "bz2": bz2.BZ2File, "xz": lzma.LZMAFile}[ext]
    with op(fileobj=io.BytesIO(data)) as f:
        out = f.read(MAX_MEMBER + 1)
    if len(out) > MAX_MEMBER:
        raise ValueError("unpacks to more than the size limit")
    return out


def _collect(path: str, data: bytes, depth: int, budget: Budget, out: list):
    """Appends (path, size, text or None, note) for this file, opening archives."""
    ext = _ext(path)
    if ext in ("gz", "bz2", "xz"):                 # one compressed file (tar.gz etc. are handled below)
        inner = path[:-len(ext) - 1]
        try:
            raw = _decompress_single(data, ext)
        except Exception as e:
            out.append((path, len(data), None, f"couldn't unpack: {str(e)[:120]}"))
            return
        budget.unpacked += len(raw)
        if len(raw) > 512 and raw[257:262] == b"ustar":
            _collect(inner + ".tar", raw, depth, budget, out)
        else:
            _collect(inner, raw, depth, budget, out)
        return
    if ARCHIVE_RE.search(path) or (ext not in DOC_EXT and data[:4] == b"PK\x03\x04" and ext not in ("jar", "apk", "whl")):
        if ext not in ("zip", "tar", "tgz", "tar.gz", "tbz", "tbz2", "tar.bz2", "txz", "tar.xz"):
            ext = "zip"
        if depth >= MAX_DEPTH:
            out.append((path, len(data), None, "archive inside an archive inside an archive: not opened"))
            return
        prefix = "" if depth == 0 else path + "/"
        try:
            for name, size, read, encrypted in _members(data, ext, budget):
                name = name.replace("\\", "/").lstrip("/")
                full = prefix + name
                budget.entries += 1
                if budget.entries > MAX_ENTRIES:
                    out.append((full, size, None, f"not read: over {MAX_ENTRIES} files"))
                    break
                if _skip_path(name):
                    continue
                if encrypted:
                    out.append((full, size, None, "password-protected"))
                    continue
                e = _ext(name)
                if e in BINARY_EXT:
                    out.append((full, size, None, "binary"))
                    continue
                if size > MAX_MEMBER:
                    out.append((full, size, None, f"over {MAX_MEMBER // 1048576} MB, not read"))
                    continue
                if budget.chars > 2 * budget.max_chars:     # plenty of text already; just list the rest
                    out.append((full, size, None, "over the size limit"))
                    continue
                if budget.unpacked + size > MAX_UNPACKED:
                    out.append((full, size, None, "not read: archive unpacks too large"))
                    continue
                raw = read()
                if len(raw) > MAX_MEMBER:
                    out.append((full, size, None, "too large"))
                    continue
                budget.unpacked += len(raw)
                _collect(full, raw, depth + 1, budget, out)
        except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError, ValueError, RuntimeError) as e:
            out.append((path, len(data), None, f"couldn't open archive: {str(e)[:120]}"))
        return
    if ext in DOC_EXT:
        try:
            t = _document(data, ext)
            budget.chars += len(t)
            out.append((path, len(data), t, ext.upper()))
        except Exception as e:
            out.append((path, len(data), None, f"couldn't read {ext.upper()}: {str(e)[:120]}"))
        return
    if ext in BINARY_EXT:
        out.append((path, len(data), None, "binary"))
        return
    t = as_text(data)
    budget.chars += len(t or "")
    out.append((path, len(data), t, None) if t is not None else (path, len(data), None, "binary"))


def read_file(name: str, data: bytes, max_chars: int = MAX_CHARS):
    items = []
    _collect(name, data, 0, Budget(max_chars), items)
    is_archive = not (len(items) == 1 and items[0][0] == name)

    # Readmes first, then everything else in archive order, so the model gets the overview early.
    order = sorted(range(len(items)), key=lambda k: (0 if README_RE.search(items[k][0]) else 1, k))
    texts, left, included, truncated = [], max_chars, set(), False
    for k in order:
        path, size, text, note = items[k]
        if text is None:
            continue
        text = text.replace("\r\n", "\n").strip("\n")
        head = f"----- FILE: {path} -----\n"
        if left <= len(head) + 200:
            truncated = True
            continue
        if len(head) + len(text) + 20 > left:
            text = text[:left - len(head) - 80] + "\n... (cut here: the rest of this file is over the size limit)"
            truncated = True
        texts.append(head + text + "\n----- END FILE -----")
        left -= len(texts[-1]) + 2
        included.add(k)

    skipped = [i for i in range(len(items)) if i not in included]
    if is_archive:
        listing = []
        for k, (path, size, text, note) in enumerate(items):
            why = "" if k in included else f"  [not included: {note or 'over the size limit'}]"
            listing.append(f"  {path} ({_size(size)}){why}")
        if len(listing) > 600:
            listing = listing[:600] + [f"  ... and {len(listing) - 600} more"]
        header = (f"===== ARCHIVE: {name} ({len(items)} files, {len(included)} included as text"
                  + (", some text was cut to fit" if truncated else "") + ") =====\nContents:\n" + "\n".join(listing))
        body = header + "\n\n" + "\n\n".join(texts) + f"\n===== END ARCHIVE: {name} ====="
    else:
        path, size, text, note = items[0]
        if text is None:
            body = f"===== FILE: {name} ({_size(size)}) could not be read as text: {note} ====="
        else:
            body = "\n\n".join(texts)
    return {"name": name + ".txt", "text": body, "files": len(items), "included": len(included),
            "skipped": len(skipped), "truncated": truncated, "chars": len(body)}
