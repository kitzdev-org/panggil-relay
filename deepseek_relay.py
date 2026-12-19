#!/usr/bin/env python3
"""Panggil relay: OpenAI-compatible reverse proxy ke panggil.net/v1.

Terima permintaan OpenAI-format (chat/completions, models) dari klien
(seperti 9router) dan mentransfer ke panggil.net/v1. Tanpa dependensi eksternal
(stdlib only).

Env:
  PANGGIL_KEY   kunci panggil.net (wajib)
  LISTEN_PORT   port yang diwakili (default 8080)
  UPSTREAM      base upstream (default https://panggil.net)

Contoh jalankan:
  PANGGIL_KEY=pg_live_... python3 deepseek_relay.py
  9router -> http://<host>:8080/v1/chat/completions
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import os, sys, json, ssl

UPSTREAM = os.environ.get("UPSTREAM", "https://panggil.net").rstrip("/")
API_KEY = os.environ.get("PANGGIL_KEY", "")
PORT = int(os.environ.get("LISTEN_PORT", "8080"))

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}

def upstream_headers(incoming):
    h = {}
    for k, v in incoming.items():
        kl = k.lower()
        if kl in HOP_BY_HOP or kl == "host":
            continue
        h[k] = v
    if API_KEY:
        h["Authorization"] = f"Bearer {API_KEY}"
    h.setdefault("Accept", "*/*")
    h.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
    return h

class Relay(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self, method, path):
        if not API_KEY:
            self._json(500, {"error": "PANGGIL_KEY belum diatur di server relay"})
            return
        url = UPSTREAM.rstrip("/") + path
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = Request(url, data=body or None, method=method, headers=upstream_headers(self.headers))
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        try:
            resp = urlopen(req, timeout=120, context=ssl_ctx)
            self.send_response(resp.status)
            for k, v in resp.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.end_headers()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
            return
        except HTTPError as e:
            data = e.read()
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
            return
        except URLError as e:
            self._json(502, {"error": "upstream gagal tercapai", "detail": str(e)})
            return

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path_only = self.path.split("?")[0].rstrip("/")
        import sys
        sys.stderr.write(f"DEBUG: path={repr(self.path)} path_only={repr(path_only)}\n")
        if path_only == "":
            self._json(200, {"status": "ok", "service": "panggil-net-relay"})
        elif path_only.startswith("/v1"):
            self._forward("GET", self.path)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path_only = self.path.split("?")[0].rstrip("/")
        import sys
        sys.stderr.write(f"DEBUG: path={repr(self.path)} path_only={repr(path_only)}\n")
        if path_only.startswith("/v1"):
            self._forward("POST", self.path)
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))

if __name__ == "__main__":
    if not API_KEY:
        print("PERINGATAN: PANGGIL_KEY kosong — semua permintaan akan ditolak 500", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Relay).serve_forever()
