#!/usr/bin/env python3
"""Local smoke test: starts the API service with a test token on a
scratch port (no models, no supplier config) and checks health,
auth, fail-closed supplier module, and extractor input validation.
Run: python3 tests/test_smoke.py"""
import json, os, subprocess, sys, time, urllib.request, urllib.error
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = "18788"; BASE = f"http://127.0.0.1:{PORT}"; TOKEN = "smoke-test-token"
env = {**os.environ, "WORKER_TOKEN": TOKEN, "WORKER_API_PORT": PORT,
       "ENABLE_BROWSER_FALLBACK": "0", "ENABLE_CLOAK_FALLBACK": "0",
       "BROWSER_ENGINE": "patchright", "CLOAKBROWSER_LICENSE_KEY": "",
       "SUPPLIER_ALLOWED_HOSTS": "", "WORKER_CONFIG": "/nonexistent.json"}
proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "src/supplier_proxy.py")],
                        env=env, cwd=os.path.join(ROOT, "src"),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
def req(path, body=None, token=None):
    r = urllib.request.Request(BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"X-Worker-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)
try:
    for _ in range(50):
        try:
            code, obj = req("/health"); break
        except Exception: time.sleep(0.2)
    assert code == 200 and obj["ok"] and obj["stateless"], (code, obj)
    print("health OK", obj)
    code, _ = req("/extract-product", {"url": "https://example.com/p/1"})
    assert code == 401, code; print("auth required OK")
    code, obj = req("/extract-product", {"url": ""}, TOKEN)
    assert code == 400 and obj["errorCode"] == "invalid", (code, obj)
    print("extract validation OK")
    code, obj = req("/supplier", {"url": "https://api.example.com/x",
                    "reason": "keyword-search"}, TOKEN)
    assert code == 403 and obj["called"] is False, (code, obj)
    print("supplier fail-closed OK")
    print("SMOKE_TEST_OK")
finally:
    proc.terminate()
    try: proc.wait(timeout=5)
    except Exception: proc.kill()
