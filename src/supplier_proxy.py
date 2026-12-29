#!/usr/bin/env python3
"""ShopWorker worker supplier-API proxy. Binds localhost only; reached
from the main server through the SSH tunnel. Token auth, host allowlist from buyer config, buyer credential
appended here from env/config (never logged).

Cost rules:
every request must carry an explicit allowed reason matching the host
and a daily budget cap blocks further supplier calls. Background refresh is
rejected here too unless the main site sends backgroundRefresh=true (admin toggle, default OFF). Responses report called/cached so
the main site counts usage exactly. Logs carry counts only, never URLs,
keywords, or credentials.
"""
import json, os, threading, time, urllib.request, urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo
from extract_product import handle_extract_request

CFG = {}
try:
    CFG = json.load(open(os.environ.get("WORKER_CONFIG", "/etc/shop-worker/config.json")))
except Exception:
    pass
TOKEN = os.environ.get("WORKER_TOKEN") or CFG.get("token", "")
# Optional supplier module: buyer supplies OWN API credentials/hosts.
# Disabled (fail-closed) until SUPPLIER_ALLOWED_HOSTS is configured.
ENABLE_SUPPLIER = os.environ.get("ENABLE_SUPPLIER_PROXY", "1") != "0"
CRED_PARAM = os.environ.get("SUPPLIER_CREDENTIAL_PARAM") or CFG.get("supplierCredentialParam", "userid")
CRED_VALUE = os.environ.get("SUPPLIER_CREDENTIAL_VALUE") or CFG.get("supplierCredential", "")
ALLOWED_HOSTS = {h.strip() for h in (os.environ.get("SUPPLIER_ALLOWED_HOSTS") or ",".join(CFG.get("supplierAllowedHosts", []))).split(",") if h.strip()}
try:
    _rh = json.loads(os.environ.get("SUPPLIER_REASON_HOSTS_JSON") or "{}") or CFG.get("supplierReasonHosts", {})
except Exception:
    _rh = {}
REASON_HOSTS = {k: set(v) for k, v in _rh.items()} if isinstance(_rh, dict) else {}
if not REASON_HOSTS and ALLOWED_HOSTS:
    REASON_HOSTS = {r: set(ALLOWED_HOSTS) for r in (
        "keyword-search","store-view","admin-search","image-search",
        "link-search","product-detail","product-open","checkout-fee",
        "admin-test","background-refresh")}
PRIORITY_REASONS = {"keyword-search", "image-search", "link-search", "product-open", "checkout-fee", "admin-search"}
SEARCH_OVERFLOW_RESERVE = 25  # product-open may not spend these; search keeps headroom
lock = threading.Lock()
_usage = None  # in-memory only, seeded from main-VPS counts


def today_key():
    try:
        return datetime.now(ZoneInfo(os.environ.get("WORKER_TIMEZONE", "UTC"))).strftime("%Y-%m-%d")
    except Exception:
        return datetime.utcnow().strftime("%Y-%m-%d")


def load_usage(seed_total=0, seed_calls=None):
    """In-memory usage for today. Main VPS counts (sent per request)
    are the source of truth: take the max so a rebuilt/restarted
    worker can never reset the daily budget gate."""
    global _usage
    if _usage is None or _usage.get("date") != today_key():
        _usage = {"date": today_key(), "total": 0, "calls": {},
                  "cacheHits": 0, "blocked": 0, "overflowCalls": 0}
    if isinstance(seed_calls, dict):
        for r, n in seed_calls.items():
            if isinstance(n, (int, float)) and n > _usage["calls"].get(r, 0):
                _usage["calls"][r] = int(n)
    if isinstance(seed_total, (int, float)) and seed_total > _usage["total"]:
        _usage["total"] = int(seed_total)
    _usage["total"] = max(_usage["total"], sum(_usage["calls"].values()))
    return _usage


def save_usage(u):
    pass  # stateless: main server persists usage; nothing written here


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # never log URLs (they can carry credentials)

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            with lock:
                u = load_usage()
            try:
                from browser_capture import (browser_enabled, browser_engine,
                                             browser_headless)
                browser, engine = browser_enabled(), browser_engine()
                headless = browser_headless()
            except Exception:
                browser, engine, headless = False, "", True
            self.reply(200, {"ok": True, "stateless": True, "today": u["total"], "cacheHits": u["cacheHits"], "calls": u.get("calls") or {}, "overflowCalls": int(u.get("overflowCalls") or 0), "blocked": u.get("blocked", 0), "browserFallback": browser, "browserEngine": engine, "browserHeadless": headless})
            return
        self.reply(404, {"error": "not found", "called": False})

    def do_POST(self):
        if self.path not in ("/supplier", "/extract-product") or not TOKEN or self.headers.get("X-Worker-Token") != TOKEN:
            self.reply(401, {"error": "unauthorized", "called": False})
            return
        if self.path == "/extract-product":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8192:
                    self.reply(413, {"ok": False, "errorCode": "invalid"}); return
                body = json.loads(self.rfile.read(n) or b"{}")
                code, obj = handle_extract_request(body)
                self.reply(code, obj)
            except Exception:
                self.reply(500, {"ok": False, "errorCode": "timeout"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            url = str(req.get("url") or "")
            reason = str(req.get("reason") or "")
            budget = req.get("dailyBudget")
            budget = int(budget) if isinstance(budget, (int, float)) and 1 <= budget <= 100000 else 300
            u = urllib.parse.urlparse(url)
            if not ENABLE_SUPPLIER or not ALLOWED_HOSTS:
                self.reply(403, {"error": "supplier proxy not configured", "called": False}); return
            if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
                self.reply(400, {"error": "host not allowed", "called": False})
                return
            if reason not in REASON_HOSTS or u.hostname not in REASON_HOSTS[reason]:
                with lock:
                    usage = load_usage(); usage["blocked"] += 1; save_usage(usage)
                print(f"[supplier-proxy] BLOCKED reason={reason or 'none'} host={u.hostname}", flush=True)
                self.reply(403, {"error": "reason not allowed", "called": False})
                return
            if reason == "background-refresh" and req.get("backgroundRefresh") is not True:
                with lock:
                    usage = load_usage(); usage["blocked"] += 1; save_usage(usage)
                print("[supplier-proxy] BLOCKED background-refresh (toggle OFF)", flush=True)
                self.reply(403, {"error": "background refresh off", "called": False})
                return
            qs = [(k, v) for k, v in urllib.parse.parse_qsl(u.query) if k != CRED_PARAM]
            # No identical-URL cache here: main server serves repeats.
            # Search-priority reserve + emergency search-only overflow.
            cap_pct = req.get("nonSearchCapPct")
            cap_pct = int(cap_pct) if isinstance(cap_pct, (int, float)) and 5 <= cap_pct <= 95 else 50
            ov_on = req.get("searchOverflowEnabled") is not False
            ov = req.get("searchOverflowDaily")
            ov = int(ov) if isinstance(ov, (int, float)) and 0 <= ov <= 10000 else 100
            with lock:
                usage = load_usage(req.get("usageTotal"), req.get("usageCalls"))
                calls = usage.get("calls") or {}
                non_search = sum(n for r, n in calls.items() if r not in PRIORITY_REASONS)
                if reason == "product-open":
                    # Explicit customer open: priority, own sub-cap
                    # (cap_pct of budget/day), search reserve protected.
                    cap = int(budget * cap_pct / 100)
                    open_used = calls.get("product-open", 0)
                    limit = budget + (max(0, ov - SEARCH_OVERFLOW_RESERVE) if ov_on else 0)
                    if open_used >= cap or usage["total"] >= limit:
                        usage["blocked"] += 1; save_usage(usage)
                        print(f"[supplier-proxy] BLOCKED product-open cap {open_used}/{cap} today={usage['total']}/{limit}", flush=True)
                        self.reply(429, {"error": "daily budget reached", "called": False})
                        return
                    if usage["total"] >= budget:
                        usage["overflowCalls"] = int(usage.get("overflowCalls") or 0) + 1
                        print(f"[supplier-proxy] OVERFLOW reason={reason} today={usage['total']}/{budget}", flush=True)
                elif reason in PRIORITY_REASONS:
                    limit = budget + (ov if ov_on else 0)
                    if usage["total"] >= limit:
                        usage["blocked"] += 1; save_usage(usage)
                        print(f"[supplier-proxy] BLOCKED budget+overflow reason={reason} today={usage['total']}/{limit}", flush=True)
                        self.reply(429, {"error": "daily budget reached", "called": False})
                        return
                    if usage["total"] >= budget:
                        usage["overflowCalls"] = int(usage.get("overflowCalls") or 0) + 1
                        print(f"[supplier-proxy] OVERFLOW reason={reason} today={usage['total']}/{budget}", flush=True)
                else:
                    cap = int(budget * cap_pct / 100)
                    if non_search >= cap or usage["total"] >= budget:
                        usage["blocked"] += 1; save_usage(usage)
                        print(f"[supplier-proxy] BLOCKED non-search cap reason={reason} nonSearch={non_search}/{cap} today={usage['total']}/{budget}", flush=True)
                        self.reply(429, {"error": "daily budget reached", "called": False})
                        return
                usage["total"] += 1
                usage["calls"][reason] = usage["calls"].get(reason, 0) + 1
                save_usage(usage)
                total = usage["total"]
            print(f"[supplier-proxy] call reason={reason} today={total}/{budget}", flush=True)
            full = urllib.parse.urlunparse(
                u._replace(query=urllib.parse.urlencode(qs + ([(CRED_PARAM, CRED_VALUE)] if CRED_VALUE else []))))
            r = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urllib.request.urlopen(r, timeout=14) as resp:
                text = resp.read().decode("utf-8", "replace")
            if CRED_VALUE:
                text = text.replace(CRED_VALUE, "[[redacted]]")
            self.reply(200, {"text": text, "cached": False, "called": True})
        except Exception as e:
            # Supplier may have been called; report called=True so the
            # site counts it and never retries/falls back (double charge).
            self.reply(502, {"error": type(e).__name__, "called": True})


if __name__ == "__main__":
    ThreadingHTTPServer((os.environ.get("WORKER_BIND", "127.0.0.1"), int(os.environ.get("WORKER_API_PORT", "8788"))), H).serve_forever()
