#!/usr/bin/env python3
"""ShopWorker fast translation service (worker server, localhost only).

Same HTTP shape as LibreTranslate (POST /translate {q,source,target})
so the site can use it as primary with LibreTranslate as fallback,
but it calls the Argos/Marian CTranslate2 models directly:
beam 2, true batching, intra_threads=2 x inter_threads=2 so two
concurrent batches use all 4 worker cores without the thread
oversubscription that made LibreTranslate take ~27s for 60 titles
(measured 2026-12-28: this service ~1.3s per batch of 10 jacket
titles, ~4.6s for 60; NLLB-200 distilled 600M int8 was slower,
10 titles in 6.4s, and no cleaner on marketing titles).

Priority: requests with header X-Worker-Priority: 1 (customer search
batch) jump ahead of background queue work at the gate.

STATELESS (2026-12-29): this worker is a free-trial VPS that may
disappear. It keeps NO cache and writes nothing to disk; the main
VPS caches every translation (translations.json) and only sends
cache misses here. Models below are replaceable downloads.
"""
import json, os, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ctranslate2
import sentencepiece as spm

PKG = os.environ.get(
    "ARGOS_PACKAGES",
    "/opt/shop-worker/packages")
PORT = int(os.environ.get("TRANSLATE_PORT", "5002"))
PAIRS = {("zh", "en"): "zh_en", ("en", "bn"): "en_bn",
         ("en", "zh"): "en_zh", ("bn", "en"): "bn_en"}

_models = {}
_lock = threading.Lock()

def model(pair):
    with _lock:
        if pair not in _models:
            base = os.path.join(PKG, f"translate-{PAIRS[pair]}-1_9")
            tr = ctranslate2.Translator(base + "/model", device="cpu",
                                        intra_threads=2, inter_threads=2)
            sp = spm.SentencePieceProcessor(
                model_file=base + "/sentencepiece.model")
            _models[pair] = (tr, sp)
        return _models[pair]

# Gate: at most 2 batches translate at once (2 x intra 2 = 4 cores).
# Priority waiters are served before background waiters.
class Gate:
    def __init__(self, slots=2):
        self.slots = slots
        self.active = 0
        self.cond = threading.Condition()
        self.waiting = []  # (priority, seq, ticket)
        self.seq = 0
    def acquire(self, priority):
        with self.cond:
            self.seq += 1
            ticket = self.seq
            self.waiting.append((0 if priority else 1, ticket))
            while True:
                self.waiting.sort()
                if self.active < self.slots and self.waiting[0][1] == ticket:
                    self.waiting.pop(0)
                    self.active += 1
                    return
                self.cond.wait(timeout=30)
    def release(self):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()

gate = Gate(2)

def split_long(text):
    """Split long description text into <=400-char sentence chunks."""
    if len(text) <= 400:
        return [text]
    parts = re.split(r"(?<=[。！？；.!?;])\s*", text)
    chunks, cur = [], ""
    for p in parts:
        if len(cur) + len(p) > 400 and cur:
            chunks.append(cur); cur = p
        else:
            cur += p
        while len(cur) > 400:
            chunks.append(cur[:400]); cur = cur[400:]
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]

def translate_batch(texts, src, tgt, priority):
    if src == tgt:
        return list(texts)
    if (src, tgt) == ("zh", "bn"):  # pivot through English
        return translate_batch(
            translate_batch(texts, "zh", "en", priority), "en", "bn", priority)
    if (src, tgt) == ("bn", "zh"):
        return translate_batch(
            translate_batch(texts, "bn", "en", priority), "en", "zh", priority)
    if (src, tgt) not in PAIRS:
        raise ValueError(f"unsupported {src}->{tgt}")
    # Dedupe within this batch only. No cross-request cache: the
    # main VPS owns the permanent translation cache.
    out = [None] * len(texts)
    todo, seen = [], {}
    for i, t in enumerate(texts):
        key = (src, tgt, t)
        if key in seen:
            seen[key].append(i)
        else:
            seen[key] = [i]
            todo.append((key, t))
    if not todo:
        return out
    # Flatten long texts into sentence chunks, remember regrouping.
    flat, groups = [], []
    for key, t in todo:
        chunks = split_long(t)
        groups.append((key, len(flat), len(chunks)))
        flat.extend(chunks)
    tr, sp = model((src, tgt))
    gate.acquire(priority)
    try:
        res = tr.translate_batch(
            [sp.encode(c, out_type=str) for c in flat],
            beam_size=2, max_batch_size=32, batch_type="examples",
            max_decoding_length=64, no_repeat_ngram_size=3,
            repetition_penalty=1.1)
    finally:
        gate.release()
    decoded = [sp.decode(r.hypotheses[0]).replace("▁", " ").strip()
               for r in res]
    for key, start, count in groups:
        joined = " ".join(decoded[start:start + count]).strip()
        for i in seen[key]:
            out[i] = joined
    return out

def norm(code):
    code = (code or "auto").lower()
    if code.startswith("zh"):
        return "zh"
    if code.startswith("bn") or code == "ben":
        return "bn"
    if code.startswith("en"):
        return "en"
    return "auto"

def detect(text):
    if re.search(r"[一-鿿]", text):
        return "zh"
    if re.search(r"[ঀ-৿]", text):
        return "bn"
    return "en"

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
        if self.path in ("/health", "/languages"):
            self.send_json(200, [{"code": c} for c in ("en", "zh", "bn")]
                           if self.path == "/languages"
                           else {"ok": True, "engine": "argos-ct2-beam2",
                                 "stateless": True})
        else:
            self.send_json(404, {"error": "not found"})
    def do_POST(self):
        _tok=os.environ.get("WORKER_TOKEN","")
        if _tok and self.headers.get("X-Worker-Token") != _tok:
            return self.send_json(401, {"error": "unauthorized"})
        if self.path != "/translate":
            return self.send_json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                return self.send_json(413, {"error": "too large"})
            b = json.loads(self.rfile.read(n) or b"{}")
            q = b.get("q")
            texts = q if isinstance(q, list) else [q or ""]
            texts = [str(t)[:2000] for t in texts[:100]]
            src, tgt = norm(b.get("source")), norm(b.get("target"))
            if tgt == "auto":
                tgt = "en"
            if src == "auto":
                src = detect(texts[0] if texts else "")
            priority = self.headers.get("X-Worker-Priority") == "1"
            t0 = time.time()
            out = translate_batch(texts, src, tgt, priority)
            print(f"[translate] {src}->{tgt} n={len(texts)} "
                  f"prio={int(priority)} {time.time()-t0:.2f}s", flush=True)
            self.send_json(200, {"translatedText": out})
        except Exception as e:
            self.send_json(500, {"error": type(e).__name__})

if __name__ == "__main__":
    for pair in PAIRS:  # warm all models at boot, not first customer
        t0 = time.time(); model(pair)
        print(f"[translate] loaded {pair} {time.time()-t0:.2f}s", flush=True)
    print(f"[translate] listening 127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
