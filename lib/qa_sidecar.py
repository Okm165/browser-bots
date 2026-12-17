#!/usr/bin/env python3
"""qa sidecar: runs INSIDE the chromium pod. MCP-over-HTTP + raw file access.
Evidence: /config/evidence. The host reaches it via the port-forward pattern."""
import json, os, time, hashlib, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EVID = Path(os.environ.get("QA_EVIDENCE", "/config/evidence")).resolve()
EVID.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("QA_PORT", "9400"))

def _safe(rel):
    p = (EVID / rel).resolve()
    if not p.is_relative_to(EVID):
        raise ValueError("path escapes evidence dir")
    return p


def files_read(a):
    p = _safe(a["path"]); off = int(a.get("offset", 0)); ln = int(a.get("length", 0))
    data = p.read_bytes(); chunk = data[off:off + ln] if ln else data[off:]
    return {"path": str(p), "bytes_total": len(data), "truncated": bool(ln) and off + ln < len(data),
            "text": chunk.decode("utf-8", "replace")}


def files_write(a):
    p = _safe(a["path"]); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(a["text"], encoding="utf-8")
    return {"path": str(p), "bytes": len(a["text"])}


def files_append(a):
    p = _safe(a["path"]); p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(a["line"].rstrip(chr(10)) + chr(10))
    return {"path": str(p)}


def files_list(a):
    base = _safe(a.get("dir", "."))
    return {"entries": [{"path": str(f.relative_to(EVID)), "bytes": f.stat().st_size}
                        for f in sorted(base.rglob("*")) if f.is_file()][:500]}


def http_fetch(a):
    req = urllib.request.Request(a["url"], data=(a.get("body") or "").encode() or None,
        method=a.get("method", "GET"), headers=a.get("headers") or {"content-type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=float(a.get("timeout", 20))) as r:
            body, status = r.read().decode("utf-8", "replace"), r.status
    except urllib.error.HTTPError as e:
        body, status = e.read().decode("utf-8", "replace"), e.code
    d = hashlib.sha256(body.encode()).hexdigest()[:16]
    out = EVID / "http" / (str(int(t0)) + "-" + d + ".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"url": a["url"], "status": status, "body": body}, indent=1))
    return {"status": status, "ms": int((time.time() - t0) * 1000), "body": body[:4000],
            "truncated": len(body) > 4000, "saved": str(out)}


def sleep(a):
    time.sleep(min(float(a.get("seconds", 1)), 120)); return {"slept": a.get("seconds", 1)}


TOOLS = {"files_read": files_read, "files_write": files_write, "files_append": files_append,
         "files_list": files_list, "http_fetch": http_fetch, "sleep": sleep}


class H(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "evidence": str(EVID)})
        if self.path.startswith("/file?"):
            qs = dict(p.split("=", 1) for p in self.path[6:].split("&") if "=" in p)
            try:
                return self._json(200, files_read({"path": qs.get("path", "")}))
            except Exception as e:
                return self._json(404, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        if n > 2_000_000:
            return self._json(413, {"error": "body too large"})
        try:
            msg = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            return self._json(400, {"error": str(e)})
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if self.path == "/mcp":
            if method == "initialize":
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "qa-sidecar", "version": "1.0.0"}}})
            if method == "tools/list":
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                    {"name": t, "description": t, "inputSchema": {"type": "object"}} for t in TOOLS]}})
            if method == "tools/call":
                try:
                    res = TOOLS[params["name"]](params.get("arguments") or {})
                    return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                        "content": [{"type": "text", "text": json.dumps(res)}]}})
                except Exception as e:
                    return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                        "content": [{"type": "text", "text": "error: " + str(e)}], "isError": True}})
            return self._json(200, {"jsonrpc": "2.0", "id": mid,
                                    "error": {"code": -32601, "message": "unknown method"}})
        if self.path.startswith("/call/"):
            try:
                return self._json(200, {"ok": True, "result": TOOLS[self.path[6:]](msg)})
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)})
        return self._json(404, {"error": "not found"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
