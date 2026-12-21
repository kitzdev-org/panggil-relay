#!/usr/bin/env python3
"""Panggil relay: OpenAI-compatible reverse proxy ke panggil.net/v1.

Terima permintaan OpenAI-format (chat/completions, models) dari klien
(seperti 9router) dan mentransfer ke panggil.net/v1. Tanpa dependensi eksternal
(stdlib only).

Env:
  PANGGIL_KEY   kunci panggil.net upstream (wajib)
  CLIENT_KEYS   kunci klien (dipisah koma), wajib untuk /v1/*
                contoh: CLIENT_KEYS=key1,key2
  LISTEN_PORT   port yang diwakili (default 8080)
  UPSTREAM      base upstream (default https://panggil.net)

/healthz dan / terbuka (untuk health check CI). /v1/* butuh header
Authorization: Bearer <salah satu CLIENT_KEYS>.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import hmac
import os, sys, json, ssl, time, sqlite3

UPSTREAM = os.environ.get("UPSTREAM", "https://panggil.net").rstrip("/")
API_KEY = os.environ.get("PANGGIL_KEY", "")
CLIENT_KEYS = [k.strip() for k in os.environ.get("CLIENT_KEYS", "").split(",") if k.strip()]
PORT = int(os.environ.get("LISTEN_PORT", "8080"))

# SQLite latency persistence (best-effort)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "latency.db")
try:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL NOT NULL,
        method TEXT NOT NULL,
        path TEXT NOT NULL,
        upstream_latency_ms REAL NOT NULL,
        relay_latency_ms REAL NOT NULL,
        total_latency_ms REAL NOT NULL,
        client_key TEXT
    )""")
    conn.commit()
    conn.close()
except Exception:
    pass

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}

def upstream_headers(incoming):
    h = {}
    for k, v in incoming.items():
        kl = k.lower()
        if kl in HOP_BY_HOP or kl in ("host", "content-length"):
            continue
        h[k] = v
    if API_KEY:
        h["Authorization"] = f"Bearer {API_KEY}"
    h.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
    h.setdefault("Content-Type", "application/json")
    return h

class Relay(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _check_client_key(self):
        if not CLIENT_KEYS:
            self._json(401, {"error": "CLIENT_KEYS belum diatur di server relay"})
            return False
        auth = self.headers.get("Authorization", "")
        parts = auth.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            self._json(401, {"error": "Bearer token diperlukan"})
            return False
        token = parts[1].strip()
        for k in CLIENT_KEYS:
            if hmac.compare_digest(token, k):
                return True
        self._json(401, {"error": "client key tidak valid"})
        return False

    SUPPORTED_MODELS = {"deepseek-v4.1-flash-1214", "deepseek-v4.1-flash-1214-thinking"}

    def _forward(self, method, path):
        if not API_KEY:
            self._json(500, {"error": "PANGGIL_KEY belum diatur di server relay"})
            return
        t0 = time.monotonic()
        url = UPSTREAM.rstrip("/") + path
        def _snip(b):
            s = b.decode("utf-8", errors="replace")
            return s if len(s) <= 1600 else f"{s[:800]}...{s[-800:]}"

        accepted_body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        print(
            f"[DEBUG_ACCEPTED] method={method} path={path} cl={self.headers.get('Content-Length')} "
            f"len={len(accepted_body)} body={_snip(accepted_body)}",
            file=sys.stderr, flush=True,
        )
        raw_body = accepted_body
        if accepted_body:
            try:
                body_obj = json.loads(accepted_body)
            except Exception:
                body_obj = None
            if isinstance(body_obj, dict):
                # panggil.net rejects "thinking" with 400 unsupported_parameter; consume it for model routing
                thinking_val = body_obj.pop("thinking", None)
                reasoning_effort = body_obj.get("reasoning_effort")
                has_thinking = (
                    (isinstance(thinking_val, dict) and thinking_val.get("type") not in ("disabled", "none", False))
                    or (not isinstance(thinking_val, dict) and bool(thinking_val))
                    or (bool(reasoning_effort) and reasoning_effort != "none")
                )
                if "model" not in body_obj or body_obj["model"] not in self.SUPPORTED_MODELS:
                    default_model = "deepseek-v4.1-flash-1214-thinking" if has_thinking else "deepseek-v4.1-flash-1214"
                    body_obj["model"] = default_model
                raw_body = json.dumps(body_obj, ensure_ascii=False).encode()
        print(
            f"[DEBUG_SENT] method={method} path={path} len={len(raw_body)} "
            f"body={_snip(raw_body)}",
            file=sys.stderr, flush=True,
        )
        req = Request(url, data=raw_body or None, method=method, headers=upstream_headers(self.headers))
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        t_up_start = time.monotonic()
        try:
            resp = urlopen(req, timeout=120, context=ssl_ctx)
            data = resp.read()  # urlopen de-chunks; full body in memory
            up_ms = (time.monotonic() - t_up_start) * 1000
            total_ms = (time.monotonic() - t0) * 1000
            relay_ms = total_ms - up_ms
            # Insert into latency DB (best‑effort)
            try:
                conn = sqlite3.connect(DB_PATH)
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO requests (timestamp, method, path, upstream_latency_ms, relay_latency_ms, total_latency_ms, client_key, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (time.time(), method, path, up_ms, relay_ms, total_ms, getattr(self, 'client_key', None), resp.status)
                )
                conn.commit()
                # Keep only last 50 rows
                conn.execute("DELETE FROM requests ORDER BY id ASC LIMIT (SELECT count(*) - 50 FROM requests)")
                conn.commit()
                conn.close()
            except Exception:
                pass
            self.send_response(resp.status)
            for k, v in resp.headers.items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Upstream-Latency-Ms", f"{up_ms:.1f}")
            self.send_header("X-Relay-Latency-Ms", f"{relay_ms:.1f}")
            self.send_header("X-Total-Latency-Ms", f"{total_ms:.1f}")
            self.end_headers()
            self.wfile.write(data)
            print(f"[LATENCY] {method} {path} status={resp.status} upstream={up_ms:.1f}ms relay={relay_ms:.1f}ms total={total_ms:.1f}ms", file=sys.stderr, flush=True)
            try:
                conn = sqlite3.connect(DB_PATH)
                cur = conn.cursor()
                cur.execute("INSERT INTO requests (timestamp, method, path, upstream_latency_ms, relay_latency_ms, total_latency_ms) VALUES (?, ?, ?, ?, ?)",
                            (time.time(), method, path, up_ms, relay_ms, total_ms))
                conn.commit()
                # Keep only last 50 rows
                conn.execute("DELETE FROM requests ORDER BY id ASC LIMIT (SELECT count(*) - 50 FROM requests)")
                conn.commit()
                conn.close()
            except Exception:
                pass
            return
        except HTTPError as e:
            data = e.read()
            # Log upstream error body for debugging 400s
            try:
                err_snippet = data[:500].decode('utf-8', errors='ignore')
            except Exception:
                err_snippet = str(data[:200])
            print(f"[UPSTREAM_ERROR] {method} {path} status={e.code} body={err_snippet}", file=sys.stderr, flush=True)

            up_ms = (time.monotonic() - t_up_start) * 1000
            total_ms = (time.monotonic() - t0) * 1000
            relay_ms = total_ms - up_ms
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Upstream-Latency-Ms", f"{up_ms:.1f}")
            self.send_header("X-Relay-Latency-Ms", f"{relay_ms:.1f}")
            self.send_header("X-Total-Latency-Ms", f"{total_ms:.1f}")
            self.end_headers()
            self.wfile.write(data)
            print(
                f"[LATENCY] {method} {path} status={e.code} upstream={up_ms:.1f}ms "
                f"relay={relay_ms:.1f}ms total={total_ms:.1f}ms",
                file=sys.stderr, flush=True)
            # ---- INSERT EVEN FOR ERROR STATUS (400, 401, 500, …) ----
            try:
                conn = sqlite3.connect(DB_PATH)
                # Ensure status column exists
                try:
                    cur = conn.cursor()
                    cur.execute("ALTER TABLE requests ADD COLUMN status INTEGER")
                    conn.commit()
                except Exception:
                    pass  # column may already exist
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO requests (timestamp, method, path, upstream_latency_ms, relay_latency_ms, total_latency_ms, client_key, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (time.time(), method, path, up_ms, relay_ms, total_ms,
                     getattr(self, 'client_key', None), e.code)
                )
                conn.commit()
                # Keep only last 50 rows
                conn.execute(
                    "DELETE FROM requests ORDER BY id ASC LIMIT (SELECT count(*) - 50 FROM requests)"
                )
                conn.commit()
                conn.close()
            except Exception:
                pass
            return
        except URLError as e:
            up_ms = (time.monotonic() - t_up_start) * 1000
            total_ms = (time.monotonic() - t0) * 1000
            print(f"[LATENCY] {method} {path} status=502 upstream={up_ms:.1f}ms total={total_ms:.1f}ms err={e}", file=sys.stderr, flush=True)
            self._json(502, {"error": "upstream gagal tercapai", "detail": str(e)})
            return

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _is_health(self, path_only):
        return path_only in ("", "/healthz")

    def do_GET(self):
        path_only = self.path.split("?")[0].rstrip("/")
        if path_only == "/v1/latency/stats":
            if not self._check_client_key():
                return
            try:
                conn = sqlite3.connect(DB_PATH)
                cur = conn.cursor()
                cur.execute("SELECT count(*), avg(upstream_latency_ms), avg(relay_latency_ms), avg(total_latency_ms), min(total_latency_ms), max(total_latency_ms) FROM (SELECT upstream_latency_ms, relay_latency_ms, total_latency_ms FROM requests ORDER BY id DESC LIMIT 50)")
                row = cur.fetchone()
                conn.close()
                stats = {
                    "count": row[0] or 0,
                    "avg_upstream_ms": round(row[1], 2) if row[1] else 0,
                    "avg_relay_ms": round(row[2], 2) if row[2] else 0,
                    "avg_total_ms": round(row[3], 2) if row[3] else 0,
                    "min_total_ms": round(row[4], 2) if row[4] else 0,
                    "max_total_ms": round(row[5], 2) if row[5] else 0,
                }
                self._json(200, stats)
            except Exception as e:
                self._json(500, {"error": str(e)})
            return
        if path_only == "/v1/latency":
            if not self._check_client_key():
                return
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute("SELECT timestamp, method, path, upstream_latency_ms, relay_latency_ms, total_latency_ms FROM requests ORDER BY id DESC LIMIT 50")
                rows = [dict(r) for r in cur.fetchall()]
                conn.close()
                self._json(200, {"recent_requests": rows})
            except Exception as e:
                self._json(500, {"error": str(e)})
            return
        if self._is_health(path_only):
            self._json(200, {"status": "ok", "service": "panggil-net-relay"})
            return
        if path_only.startswith("/v1"):
            if not self._check_client_key():
                print(
                    f"[LATENCY] GET {path_only} status=401 unauthorized",
                    file=sys.stderr, flush=True)
                return
            self._forward("GET", self.path)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path_only = self.path.split("?")[0].rstrip("/")
        if self._is_health(path_only):
            self._json(200, {"status": "ok", "service": "panggil-net-relay"})
            return
        if path_only.startswith("/v1"):
            if not self._check_client_key():
                print(
                    f"[LATENCY] POST {path_only} status=401 unauthorized",
                    file=sys.stderr, flush=True)
                return
            self._forward("POST", self.path)
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        # Suppressed: use [LATENCY] stderr lines instead
        pass

if __name__ == "__main__":
    if not API_KEY:
        print("PERINGATAN: PANGGIL_KEY kosong — /v1/* akan ditolak 500", file=sys.stderr)
    if not CLIENT_KEYS:
        print("PERINGATAN: CLIENT_KEYS kosong — /v1/* akan ditolak 401", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Relay).serve_forever()
