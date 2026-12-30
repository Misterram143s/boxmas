#!/usr/bin/env python3
"""A tiny local stand-in for the Sprites Box gateway, so Boxmas can be tested
end to end without touching a real Box account. Not part of the deploy."""
import json
import re
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

STATE = {"folders": {"0": {"name": "All Files", "items": []}}, "files": {}}


def new_id():
    return str(uuid.uuid4().int)[:12]


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        if path.startswith("/v1/gateway"):
            path = "/" + path.split("/", 5)[-1].lstrip("/")
        if path.endswith("/items"):
            fid = path.split("/")[3]
            f = STATE["folders"].get(fid)
            if f is None:
                return self._send(404, {"message": "folder not found"})
            entries = []
            for item in f["items"]:
                if item["type"] == "file":
                    meta = STATE["files"][item["id"]]
                    entries.append({k: v for k, v in meta.items() if not k.startswith("_")})
                else:
                    entries.append({"type": "folder", "id": item["id"], "name": item["name"]})
            return self._send(200, {"entries": entries, "total_count": len(entries)})
        m = re.match(r"^/2\.0/files/([^/]+)/content$", path)
        if m:
            meta = STATE["files"].get(m.group(1))
            if not meta:
                return self._send(404, {"message": "file not found"})
            return self._send(200, meta["_data"], "application/octet-stream")
        return self._send(404, {"message": "no route " + path})

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        if path.startswith("/v1/gateway"):
            path = "/" + path.split("/", 5)[-1].lstrip("/")
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if path == "/2.0/folders":
            body = json.loads(raw or b"{}")
            fid = new_id()
            STATE["folders"][fid] = {"name": body.get("name"), "items": []}
            parent = str((body.get("parent") or {}).get("id", "0"))
            STATE["folders"].setdefault(parent, {"name": "x", "items": []})
            STATE["folders"][parent]["items"].append({"type": "folder", "id": fid, "name": body.get("name")})
            return self._send(201, {"type": "folder", "id": fid, "name": body.get("name")})
        if path == "/2.0/files/content":
            ctype = self.headers.get("Content-Type", "")
            boundary = ctype.split("boundary=")[-1].encode()
            parts = raw.split(b"--" + boundary)
            attrs, fname, data = {}, "unnamed", b""
            for part in parts:
                if b'name="attributes"' in part:
                    head, _, rest = part.partition(b"\r\n\r\n")
                    attrs = json.loads(rest.rsplit(b"\r\n", 1)[0])
                elif b'name="file"' in part:
                    head, _, rest = part.partition(b"\r\n\r\n")
                    m = re.search(rb'filename="([^"]+)"', head)
                    if m:
                        fname = m.group(1).decode()
                    data = rest[:-2] if rest.endswith(b"\r\n") else rest
            fid = new_id()
            parent = str((attrs.get("parent") or {}).get("id", "0"))
            meta = {"type": "file", "id": fid, "name": attrs.get("name", fname),
                    "size": len(data), "extension": fname.rsplit(".", 1)[-1].lower(),
                    "modified_at": "2026-12-30T12:00:00Z", "_data": data}
            STATE["files"][fid] = meta
            STATE["folders"].setdefault(parent, {"name": "x", "items": []})
            STATE["folders"][parent]["items"].append({"type": "file", "id": fid})
            return self._send(201, {"entries": [{k: v for k, v in meta.items() if not k.startswith("_")}]})
        return self._send(404, {"message": "no route " + path})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9001
    print("mock gateway on %d" % port, flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
