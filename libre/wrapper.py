#!/usr/bin/env python3
"""Token-auth wrapper in front of worker LibreTranslate (localhost only).

LibreTranslate itself listens on 127.0.0.1:5004 with no auth (never
exposed). This wrapper listens on 127.0.0.1:5003, requires the same
X-Worker-Token as kbtranslate/supplier (WORKER_TOKEN env, mode-600
EnvironmentFile), and splits each batch into KB_LIBRE_PARALLEL chunks (default: CPU
count) run in parallel, so a batch of 10 uses every core. A semaphore
caps concurrent upstream sub-calls at the same count so overlapping
customer batches queue instead of oversubscribing. Stateless: no cache, no disk writes; main caches.
"""
import hmac, json, os, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("KB_LIBRE_WRAPPER_PORT", "5003"))
UPSTREAM = os.environ.get("KB_LIBRE_UPSTREAM", "http://127.0.0.1:5004")
TOKEN = os.environ.get("WORKER_TOKEN", "")
PARALLEL = max(1, int(os.environ.get("KB_LIBRE_PARALLEL") or os.cpu_count() or 2))
_gate = threading.Semaphore(PARALLEL)
_pool = ThreadPoolExecutor(max_workers=PARALLEL * 2)


def lt_code(code):
    code = (code or "auto").lower()
    if code.startswith("zh"):
        return "zh-Hans"
    if code.startswith("bn") or code == "ben":
        return "bn"
    if code.startswith("en"):
        return "en"
    return "auto"


def upstream_translate(texts, source, target):
    body = json.dumps({"q": texts, "source": source, "target": target,
                       "format": "text"}).encode()
    req = urllib.request.Request(
        UPSTREAM + "/translate", data=body,
        headers={"Content-Type": "application/json"})
    with _gate:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
    out = data.get("translatedText")
    return out if isinstance(out, list) else [out or ""]


def translate_batch(texts, source, target):
    if len(texts) <= 1:
        return upstream_translate(texts, source, target)
    n = min(PARALLEL, len(texts))
    k = (len(texts) + n - 1) // n
    chunks = [texts[i:i + k] for i in range(0, len(texts), k)]
    futs = [_pool.submit(upstream_translate, c, source, target)
            for c in chunks]
    out = []
    for f in futs:
        out.extend(f.result())
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            try:
                with urllib.request.urlopen(UPSTREAM + "/languages",
                                            timeout=5) as r:
                    langs = [x.get("code") for x in json.loads(r.read())]
                self.send_json(200, {"ok": True, "engine": "libretranslate",
                                     "stateless": True, "languages": langs,
                                     "parallelChunks": PARALLEL, "cores": PARALLEL})
            except Exception:
                self.send_json(503, {"ok": False,
                                     "engine": "libretranslate"})
        elif self.path == "/languages":
            try:
                with urllib.request.urlopen(UPSTREAM + "/languages",
                                            timeout=5) as r:
                    self.send_json(200, json.loads(r.read()))
            except Exception:
                self.send_json(503, {"error": "upstream down"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/translate":
            return self.send_json(404, {"error": "not found"})
        if not TOKEN or not hmac.compare_digest(
                self.headers.get("X-Worker-Token", ""), TOKEN):
            return self.send_json(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                return self.send_json(413, {"error": "too large"})
            b = json.loads(self.rfile.read(n) or b"{}")
            q = b.get("q")
            single = not isinstance(q, list)
            texts = [q or ""] if single else q
            texts = [str(t)[:2000] for t in texts[:100]]
            source, target = lt_code(b.get("source")), lt_code(b.get("target"))
            if target == "auto":
                target = "en"
            t0 = time.time()
            out = translate_batch(texts, source, target)
            print(f"[kb-libre] {source}->{target} n={len(texts)} "
                  f"{time.time()-t0:.2f}s", flush=True)
            self.send_json(200, {"translatedText":
                                 out[0] if single and out else out})
        except Exception as e:
            self.send_json(500, {"error": type(e).__name__})


if __name__ == "__main__":
    print(f"[kb-libre] wrapper 127.0.0.1:{PORT} -> {UPSTREAM}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
