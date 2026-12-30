#!/usr/bin/env python3
"""
Boxmas - a personal agent that lives on a Fly.io Sprite and works on a Box folder.

It plans, then acts, through the Box Sprites connector: the Box credential never
exists on this machine, every call goes to the Sprites gateway, which attaches it.

Flow of one run:
  plan -> list folder -> read files -> analyse -> write a brief -> file the brief
  back into Box -> verify it landed

No model is used. Every decision is a rule you can read in analyse(), so the
agent cannot invent a deadline that is not in a file. Every step is recorded in
the run trace, so you can see exactly what it did and what it refused to do.
"""

import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("BOXMAS_PORT", "8080"))
IST = timezone(timedelta(hours=5, minutes=30))
TEXT_EXT = {
    "txt", "md", "markdown", "csv", "json", "log", "yml", "yaml", "html",
    "htm", "xml", "ini", "cfg", "py", "js", "ts", "sh", "sql", "rtf",
}
MAX_READ_BYTES = 1_500_000
RUNS = {}
RUNS_LOCK = threading.Lock()

# ---------------------------------------------------------------- gateway ----

_GW_CACHE = {}


def gateway_base():
    """Find the Box connector's gateway URL for this Sprite.

    The gateway tells us which connectors this Sprite may use. We never see the
    Box token; we only get a base URL that the gateway authorises per request.
    """
    if "box" in _GW_CACHE:
        return _GW_CACHE["box"]
    override = os.environ.get("BOXMAS_GATEWAY")
    if override:
        _GW_CACHE["box"] = override.rstrip("/")
        return _GW_CACHE["box"]
    url = "http://sprite.internal/v1/gateway/list"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("could not read the Sprite connector list: %s" % exc)
    for bucket in ("connections", "restricted", "available"):
        for conn in payload.get(bucket) or []:
            blob = json.dumps(conn).lower()
            if "box" not in blob:
                continue
            base = conn.get("gateway_base_url")
            if base:
                _GW_CACHE["box"] = base.rstrip("/")
                return _GW_CACHE["box"]
            raise RuntimeError(
                "the Box connector exists but this Sprite may not use it: %s"
                % (conn.get("access_reason") or conn.get("next_step") or bucket)
            )
    raise RuntimeError(
        "no Box connector is connected to this organization; add one in the Fly "
        "dashboard under Sprites -> Connectors, then run again"
    )


def gw_request(path, method="GET", body=None, headers=None, timeout=60):
    """Call the Box API through the Sprites gateway. No Authorization header:
    the gateway adds the stored credential itself."""
    base = gateway_base()
    url = base + (path if path.startswith("/") else "/" + path)
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, raw, dict(r.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def gw_json(path, **kw):
    status, raw, _ = gw_request(path, **kw)
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        data = {"raw": text[:2000]}
    if status >= 400:
        msg = ""
        if isinstance(data, dict):
            msg = data.get("message") or json.dumps(data)[:400]
        raise RuntimeError("Box gateway %s -> %s %s" % (path, status, msg))
    return data


# ------------------------------------------------------------------ box -----


def list_folder(folder_id):
    fields = "id,type,name,size,modified_at,extension,created_at"
    data = gw_json(
        "/2.0/folders/%s/items?limit=200&fields=%s"
        % (urllib.parse.quote(str(folder_id)), fields)
    )
    return data.get("entries") or []


def download_file(file_id):
    status, raw, _ = gw_request("/2.0/files/%s/content" % urllib.parse.quote(str(file_id)))
    if status >= 400:
        raise RuntimeError("download of file %s failed with %s" % (file_id, status))
    return raw


def upload_file(folder_id, filename, content_bytes, content_type="text/markdown"):
    """Upload a new file into a Box folder through the gateway (multipart)."""
    boundary = "----boxmas" + uuid.uuid4().hex
    attributes = json.dumps({"name": filename, "parent": {"id": str(folder_id)}})
    parts = []
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(b'Content-Disposition: form-data; name="attributes"\r\n')
    parts.append(b"Content-Type: application/json\r\n\r\n")
    parts.append(attributes.encode() + b"\r\n")
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(
        ('Content-Disposition: form-data; name="file"; filename="%s"\r\n' % filename).encode()
    )
    parts.append(("Content-Type: %s\r\n\r\n" % content_type).encode())
    parts.append(content_bytes + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    path = os.environ.get("BOXMAS_UPLOAD_PATH", "/upload/files/content")
    status, raw, _ = gw_request(
        path,
        method="POST",
        body=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary},
        timeout=120,
    )
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        data = {"raw": text[:1000]}
    if status >= 400:
        raise RuntimeError("upload failed with %s: %s" % (status, text[:400]))
    entries = data.get("entries") or []
    return entries[0] if entries else data


def create_folder(parent_id, name):
    body = json.dumps({"name": name, "parent": {"id": str(parent_id)}}).encode()
    return gw_json(
        "/2.0/folders",
        method="POST",
        body=body,
        headers={"Content-Type": "application/json"},
    )


# -------------------------------------------------------------- analysis ----

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
DATE_PATTERNS = [
    re.compile(r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")\.?\s+(\d{4})\b", re.I),
    re.compile(r"\b(" + "|".join(MONTHS) + r")\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.I),
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
]
ACTION_WORDS = (
    "submit", "apply", "sign", "pay", "renew", "reply", "send", "upload",
    "deadline", "due", "closes", "expires", "before", "must", "todo",
    "to do", "remember", "invoice", "renewal", "action",
)


def parse_dates(text):
    found = []
    for pat in DATE_PATTERNS:
        for m in pat.finditer(text):
            g = [x for x in m.groups() if x]
            try:
                if len(g) == 3 and g[0].isdigit() and g[1].isdigit() and g[2].isdigit():
                    y, mo, d = int(g[0]), int(g[1]), int(g[2])
                elif g[0].isdigit():
                    d, mo, y = int(g[0]), MONTHS[g[1].lower()[:4] if len(g[1]) > 3 else g[1].lower()[:3]], int(g[2])
                else:
                    mo, d, y = MONTHS[g[0].lower()[:4] if len(g[0]) > 3 else g[0].lower()[:3]], int(g[1]), int(g[2])
                found.append(datetime(y, mo, d))
            except Exception:  # noqa: BLE001
                continue
    return found


def guess_kind(name, text):
    low = name.lower()
    if "resume" in low or "cv" in low:
        return "resume"
    if any(w in low for w in ("invoice", "receipt", "bill")):
        return "money"
    if any(w in low for w in ("rule", "terms", "guideline", "brief", "requirement")):
        return "rules"
    if any(w in low for w in ("note", "script", "draft", "plan")):
        return "notes"
    if text and re.search(r"@\w+\.", text):
        return "contact"
    return "file"


def analyse(files, today):
    """Deterministic analysis. Every line here is a rule, not a model guess."""
    by_hash = {}
    findings = []
    for f in files:
        if f.get("_hash"):
            by_hash.setdefault(f["_hash"], []).append(f["name"])
        text = f.get("_text") or ""
        dates = [d for d in parse_dates(text) if d.date() >= today.date()]
        upcoming = sorted(set(d.date() for d in dates))[:3]
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        actions = [ln for ln in lines if any(w in ln.lower() for w in ACTION_WORDS)]
        f["kind"] = guess_kind(f["name"], text)
        f["upcoming"] = [d.isoformat() for d in upcoming]
        f["actions"] = actions[:4]
        if (upcoming or actions) and not f["name"].startswith("boxmas-brief-"):
            findings.append(f)
    dupes = {h: names for h, names in by_hash.items() if len(names) > 1}
    return findings, dupes


def build_brief(folder_id, files, findings, dupes, today, goal):
    out = []
    out.append("# Boxmas brief")
    out.append("")
    out.append("Folder `%s`, read %s IST." % (folder_id, today.strftime("%d %b %Y %H:%M")))
    if goal:
        out.append("")
        out.append("What you asked: %s" % goal)
    out.append("")
    out.append("## What is in this folder")
    out.append("")
    if not files:
        out.append("- It is empty.")
    for f in files:
        line = "- **%s** (%s, %s" % (f["name"], f.get("kind", "file"), f.get("size_h", "?"))
        if f.get("_text"):
            line += ", %d words" % len(f["_text"].split())
        else:
            line += ", not read: binary or too large"
        line += ")"
        out.append(line)
    out.append("")
    out.append("## What needs action")
    out.append("")
    if not findings:
        out.append("- Nothing in this folder names a date or an action.")
    for f in findings:
        if f["upcoming"]:
            out.append("- **%s** mentions %s" % (f["name"], ", ".join(f["upcoming"])))
        for a in f["actions"]:
            out.append("  - `%s`" % a[:160])
    out.append("")
    if dupes:
        out.append("## Same content under more than one name")
        out.append("")
        for names in dupes.values():
            out.append("- %s" % ", ".join(names))
        out.append("")
    quiet = [f["name"] for f in files if f.get("_text") and not f.get("upcoming")
             and not f.get("actions") and not f["name"].startswith("boxmas-brief-")]
    if quiet:
        out.append("## Quiet files")
        out.append("")
        out.append("- %s" % ", ".join(quiet))
        out.append("")
    out.append("## How this was made")
    out.append("")
    out.append(
        "Boxmas listed the folder and read %d of %d files through the Box Sprites "
        "connector. It did not delete, move or share anything, because the connector "
        "does not forward those calls. No model was used: the dates and action lines "
        "above are quoted from the files themselves." % (
            len([f for f in files if f.get("_text")]), len(files))
    )
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ runs ----


def log_step(run, name, detail, ok=True):
    run["steps"].append({
        "at": datetime.now(IST).strftime("%H:%M:%S"),
        "step": name,
        "detail": detail,
        "ok": ok,
    })
    run["updated"] = time.time()


def execute_run(run_id, folder_id, goal):
    run = RUNS[run_id]
    today = datetime.now(IST)
    try:
        log_step(run, "plan", "goal: %s" % (goal or "keep this folder in order"))
        log_step(run, "connector", "found the Box gateway: %s" % gateway_base())

        entries = list_folder(folder_id)
        files = [e for e in entries if e.get("type") == "file"]
        folders = [e for e in entries if e.get("type") == "folder"]
        log_step(run, "list", "%d files, %d folders" % (len(files), len(folders)))

        read = 0
        for f in files:
            ext = (f.get("extension") or "").lower()
            size = int(f.get("size") or 0)
            f["size_h"] = human_size(size)
            if ext in TEXT_EXT and size <= MAX_READ_BYTES:
                try:
                    raw = download_file(f["id"])
                    f["_text"] = raw.decode("utf-8", "replace")
                    f["_hash"] = hashlib.sha256(raw).hexdigest()
                    read += 1
                    log_step(run, "read", "%s (%s)" % (f["name"], f["size_h"]))
                except Exception as exc:  # noqa: BLE001
                    log_step(run, "read", "%s: %s" % (f["name"], exc), ok=False)
            else:
                log_step(run, "skip", "%s: %s" % (f["name"], "binary or too large"))
        log_step(run, "analyse", "read %d of %d files, no model used" % (read, len(files)))

        findings, dupes = analyse(files, today)
        log_step(run, "findings", "%d files need attention, %d duplicate groups"
                 % (len(findings), len(dupes)))

        brief = build_brief(folder_id, files, findings, dupes, today, goal)
        run["brief"] = brief
        name = "boxmas-brief-%s.md" % today.strftime("%Y-%m-%d-%H%M")
        try:
            uploaded = upload_file(folder_id, name, brief.encode("utf-8"))
            run["filed"] = {"name": name, "id": uploaded.get("id")}
            log_step(run, "file back", "uploaded %s to Box (id %s)" % (name, uploaded.get("id")))
        except Exception as exc:  # noqa: BLE001
            run["filed"] = {"name": name, "id": None, "error": str(exc)}
            log_step(run, "file back", "upload failed: %s" % exc, ok=False)

        try:
            after = list_folder(folder_id)
            landed = [e for e in after if e.get("name") == name]
            if landed:
                log_step(run, "verify", "the brief is in the folder (id %s)" % landed[0].get("id"))
            else:
                log_step(run, "verify", "the brief is not visible in the folder yet", ok=False)
        except Exception as exc:  # noqa: BLE001
            log_step(run, "verify", "could not re-list: %s" % exc, ok=False)

        run["status"] = "done"
        log_step(run, "done", "brief written and filed back")
    except Exception as exc:  # noqa: BLE001
        run["status"] = "failed"
        run["error"] = str(exc)
        log_step(run, "failed", str(exc), ok=False)


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def ask(folder_id, question):
    """Deterministic search over the folder: no model, so it quotes, never invents."""
    words = [w for w in re.findall(r"[a-zA-Z0-9]{3,}", question.lower())]
    entries = list_folder(folder_id)
    hits = []
    for f in entries:
        if f.get("type") != "file" or f["name"].startswith("boxmas-brief-"):
            continue
        ext = (f.get("extension") or "").lower()
        if ext not in TEXT_EXT:
            continue
        try:
            text = download_file(f["id"]).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            continue
        best = []
        for i, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            score = sum(1 for w in words if w in low)
            if score:
                best.append((score, i, line.strip()[:300]))
        best.sort(reverse=True)
        for score, line_no, line in best[:2]:
            hits.append({"file": f["name"], "line": line_no, "text": line, "score": score})
    hits.sort(key=lambda h: -h["score"])
    return hits[:5]


# ------------------------------------------------------------------- web ----

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Boxmas</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--ink:#0d1117;--card:#161b22;--line:#30363d;--text:#e6edf3;--dim:#8b949e;--red:#e05252;--green:#3fb950}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 50% -10%,#1b2430,#0d1117 60%);color:var(--text);
font:16px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:900px;margin:0 auto;padding:40px 20px 80px}
h1{font-size:44px;margin:0 0 4px;letter-spacing:-1px}
h1 span{color:var(--red)}
.sub{color:var(--dim);margin:0 0 28px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;margin:0 0 18px}
label{display:block;font-size:13px;color:var(--dim);margin:0 0 6px;text-transform:uppercase;letter-spacing:.06em}
input,textarea{width:100%;background:#0d1117;border:1px solid var(--line);border-radius:9px;color:var(--text);
padding:11px 12px;font:inherit}
textarea{min-height:70px;resize:vertical}
.row{display:flex;gap:12px;flex-wrap:wrap}
.row>div{flex:1 1 200px}
button{margin-top:16px;background:var(--red);color:#fff;border:0;border-radius:9px;padding:12px 22px;
font:inherit;font-weight:600;cursor:pointer}
button:disabled{opacity:.5;cursor:default}
.step{display:flex;gap:10px;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;
padding:5px 0;border-bottom:1px dashed #21262d}
.step b{color:var(--green);font-weight:600;min-width:88px}
.step.bad b{color:var(--red)}
.step span{color:var(--dim)}
pre{white-space:pre-wrap;word-break:break-word;background:#0d1117;border:1px solid var(--line);
border-radius:10px;padding:16px;font:14px/1.6 ui-monospace,Menlo,monospace}
.foot{color:var(--dim);font-size:13px;margin-top:26px}
.badge{display:inline-block;font-size:12px;color:var(--green);border:1px solid #1f6feb55;
background:#1f6feb22;border-radius:999px;padding:3px 10px;margin-left:8px}
</style></head><body><div class="wrap">
<h1>Box<span>mas</span><span class="badge">on a Fly.io Sprite</span></h1>
<p class="sub">A personal agent for your Box. It reads a folder through the Box Sprites connector,
says what needs doing, and files its own brief back into Box. The Box token never touches this machine.</p>

<div class="card">
  <div class="row">
    <div><label>Box folder id</label><input id="folder" value="0" placeholder="0 is the root folder"></div>
    <div><label>What should it look at?</label><input id="goal" value="What in this folder needs action next?"></div>
  </div>
  <button id="run">Run the agent</button>
  <button id="seed" style="background:#21262d;color:var(--text)">Seed a demo folder</button>
</div>

<div class="card" id="traceCard" style="display:none">
  <label>What it did</label>
  <div id="trace"></div>
</div>

<div class="card" id="briefCard" style="display:none">
  <label>Brief</label>
  <pre id="brief"></pre>
</div>

<p class="foot">No model is used: dates and action lines are quoted from your own files.
Boxmas cannot delete, move or share anything through the connector.</p>
</div>
<script>
const $=id=>document.getElementById(id);
async function post(path, body){
  const r = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return r.json();
}
async function poll(id){
  $('traceCard').style.display='block';
  for(;;){
    const s = await (await fetch('/api/run/'+id)).json();
    $('trace').innerHTML = s.steps.map(x=>`<div class="step ${x.ok?'':'bad'}"><b>${x.step}</b><span>${x.at} ${esc(x.detail)}</span></div>`).join('');
    if(s.brief){ $('briefCard').style.display='block'; $('brief').textContent=s.brief; }
    if(s.status!=='running') return s;
    await new Promise(r=>setTimeout(r,900));
  }
}
function esc(s){return (s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
$('run').onclick=async()=>{
  $('run').disabled=true; $('briefCard').style.display='none';
  try{
    const {run_id} = await post('/api/run',{folder_id:$('folder').value.trim(),goal:$('goal').value.trim()});
    await poll(run_id);
  }finally{ $('run').disabled=false; }
};
$('seed').onclick=async()=>{
  $('seed').disabled=true;
  try{
    const r = await post('/api/seed',{});
    if(r.folder_id){ $('folder').value=r.folder_id; }
    alert(r.message||'demo folder ready');
  }finally{ $('seed').disabled=false; }
};
</script></body></html>
"""

SEED_FILES = {
    "flight-brief.txt": (
        "FLIGHT BRIEF - Night sequence\n\n"
        "Shoot 3 and 4 move to the second location.\n"
        "Send the revised call sheet to the crew before 2 Jan 2027.\n"
        "Camera department needs the new lens list by 5 Jan 2027.\n"
        "Sound: confirm the boom operator.\n"
    ),
    "hackathon-notes.md": (
        "# Contest notes\n\n"
        "- Fly.io Hack-mas: submit the code link and the demo link before 1 Jan 2027.\n"
        "- Box partner prize needs the Box connector, so the entry must use it.\n"
        "- Post the demo on X and tag @flydotio.\n"
        "- TODO: record the demo with voice over.\n"
    ),
    "invoice-draft.txt": (
        "Invoice 2026-14\n\n"
        "Editorial work, 12 days.\n"
        "Payment due 9 Jan 2027.\n"
        "Reply to the producer once the invoice is signed.\n"
    ),
    "notes-copy.txt": (
        "# Contest notes\n\n"
        "- Fly.io Hack-mas: submit the code link and the demo link before 1 Jan 2027.\n"
        "- Box partner prize needs the Box connector, so the entry must use it.\n"
        "- Post the demo on X and tag @flydotio.\n"
        "- TODO: record the demo with voice over.\n"
    ),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "Boxmas/1.0"

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/healthz":
            try:
                base = gateway_base()
                return self._send(200, {"ok": True, "box_gateway": base})
            except Exception as exc:  # noqa: BLE001
                return self._send(200, {"ok": False, "box_gateway": None, "error": str(exc)})
        if path.startswith("/api/run/"):
            run_id = path.rsplit("/", 1)[-1]
            run = RUNS.get(run_id)
            if not run:
                return self._send(404, {"error": "no such run"})
            return self._send(200, {
                "status": run["status"], "steps": run["steps"],
                "brief": run.get("brief"), "filed": run.get("filed"),
                "error": run.get("error"),
            })
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad json"})
        if path == "/api/run":
            folder_id = str(body.get("folder_id") or "0").strip() or "0"
            run_id = uuid.uuid4().hex[:12]
            with RUNS_LOCK:
                RUNS[run_id] = {"status": "running", "steps": [], "brief": None,
                                "filed": None, "updated": time.time()}
            threading.Thread(target=execute_run,
                             args=(run_id, folder_id, (body.get("goal") or "").strip()),
                             daemon=True).start()
            return self._send(200, {"run_id": run_id})
        if path == "/api/ask":
            try:
                hits = ask(str(body.get("folder_id") or "0"), body.get("question") or "")
                return self._send(200, {"hits": hits})
            except Exception as exc:  # noqa: BLE001
                return self._send(500, {"error": str(exc)})
        if path == "/api/seed":
            try:
                stamp = datetime.now(IST).strftime("%d %b %H:%M:%S")
                folder = create_folder("0", "Boxmas demo " + stamp)
                fid = folder.get("id")
                for name, text in SEED_FILES.items():
                    upload_file(fid, name, text.encode(), "text/plain")
                return self._send(200, {"folder_id": fid,
                                        "message": "demo folder %s created with %d files" % (fid, len(SEED_FILES))})
            except Exception as exc:  # noqa: BLE001
                return self._send(500, {"error": str(exc)})
        return self._send(404, {"error": "not found"})


def main():
    socket.setdefaulttimeout(60)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("boxmas listening on %d" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
