#!/usr/bin/env python3
"""Panel tests: mock translate/API services + real panel subprocess.
Checks login/session/CSRF, masked config (secrets absent), dashboard
status, translate + extractor test proxies, restart allowlist with
graceful non-systemd handling, bounded/redacted logs, update check.
Run: python3 tests/test_panel.py"""
import json, os, subprocess, sys, threading, time, urllib.request, urllib.error, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ["SUPPLIER_CREDENTIAL_VALUE"] = "unit-test-credential-value"
import panel  # noqa: E402  (unit checks for redact/masking)
assert "unit-test-credential-value" not in panel.redact("x userid=unit-test-credential-value y")
assert "abc123" not in panel.redact("https://h.example/p?token=abc123")
assert panel.masked_config()["SUPPLIER_CREDENTIAL_VALUE"].startswith("••••")
print("redact/mask unit OK")

# --- mock translate + API services ---
class Mock(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self._send({"ok": True, "today": 7, "calls": {"keyword-search": 7},
                    "blocked": 1, "overflowCalls": 0, "cacheHits": 2})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        assert self.headers.get("X-Worker-Token") == "panel-test-worker-token"
        if self.path == "/translate":
            self._send({"translatedText": [f"[{body['source']}->{body['target']}] {body['q'][0]}"]})
        else:
            self._send({"ok": True, "image": "https://img.example/p.jpg",
                        "imageUrl": "https://img.example/p.jpg",
                        "imageBase64": "U0VDUkVULVNDUkVFTlNIT1Q=",
                        "imageContentType": "image/jpeg",
                        "captureMethod": "patchright-element",
                        "browserEngine": "patchright",
                        "title": "Mock product", "slugTitle": "mock product"})

mock = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
threading.Thread(target=mock.serve_forever, daemon=True).start()
MPORT = mock.server_address[1]

PORT = "18790"; BASE = f"http://127.0.0.1:{PORT}"
env = {**os.environ, "PANEL_PORT": PORT, "PANEL_BIND": "127.0.0.1",
       "ENABLE_BROWSER_FALLBACK": "0", "ENABLE_CLOAK_FALLBACK": "0",
       "BROWSER_ENGINE": "patchright", "CLOAKBROWSER_LICENSE_KEY": "",
       "BROWSER_PROXY": "http://user:panel-test-browser-proxy@proxy.example:8080",
       "PANEL_EMAIL": "Admin@Example.com", "PANEL_PASSWORD": "panel-test-password", "WORKER_TOKEN": "panel-test-worker-token",
       "SUPPLIER_CREDENTIAL_VALUE": "panel-test-supplier-credential",
       "SUPPLIER_ALLOWED_HOSTS": "api.example-supplier.com",
       "TRANSLATE_URL": f"http://127.0.0.1:{MPORT}",
       "WORKER_API_URL": f"http://127.0.0.1:{MPORT}",
       "PANEL_UPDATE_URL": f"http://127.0.0.1:{MPORT}/version"}
# mock /version returns health JSON (no version) -> configured check still ok path;
# use a tiny version server instead for a real latest value
class Ver(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        b = b"9.9.9\n"; self.send_response(200)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
ver = ThreadingHTTPServer(("127.0.0.1", 0), Ver)
threading.Thread(target=ver.serve_forever, daemon=True).start()
env["PANEL_UPDATE_URL"] = f"http://127.0.0.1:{ver.server_address[1]}/VERSION"

proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "src/panel.py")],
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

def req(path, body=None, cookie=None, csrf=None, form=False):
    data, headers = None, {}
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode(); headers["Content-Type"] = "application/json"
    if cookie: headers["Cookie"] = cookie
    if csrf: headers["X-CSRF-Token"] = csrf
    r = urllib.request.Request(BASE + path, data=data, headers=headers,
                               method="POST" if body is not None else "GET")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k): return None
    try:
        with urllib.request.build_opener(NoRedirect).open(r, timeout=10) as resp:
            return resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers

try:
    for _ in range(50):
        try:
            code, text, _ = req("/health"); break
        except Exception:
            time.sleep(0.2)
    assert code == 200 and json.loads(text)["service"] == "panel", text
    print("panel health OK")
    code, _, _ = req("/api/status"); assert code == 401, code
    code, text, _ = req("/"); assert "Panel password" in text and 'name="email"' in text
    code, _, _ = req("/login", {"email": "admin@example.com", "password": "wrong"}, form=True); assert code == 401, code
    code, _, _ = req("/login", {"email": "wrong@example.com", "password": "panel-test-password"}, form=True); assert code == 401, code
    print("unauth + wrong password OK")
    code, _, hdrs = req("/login", {"email": "ADMIN@example.com", "password": "panel-test-password"}, form=True)
    assert code == 303, code
    set_cookie = hdrs.get("Set-Cookie", "")
    assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie, set_cookie
    cookie = set_cookie.split(";")[0]
    code, text, _ = req("/", cookie=cookie)
    assert "Worker Dashboard" in text and "Translation" in text
    csrf = text.split('const CSRF="')[1].split('"')[0]
    print("login + session cookie + dashboard OK")

    code, text, _ = req("/api/status", cookie=cookie)
    assert code == 200, text
    for secret in ("panel-test-password", "panel-test-worker-token",
                   "panel-test-supplier-credential",
                   "panel-test-browser-proxy"):
        assert secret not in text, f"leaked {secret}"
    st = json.loads(text)
    assert st["system"]["memory"]["total"] > 0 and st["system"]["disk"]["total"] > 0
    assert {s["key"] for s in st["services"]} == {"translate", "api", "queue", "panel"}
    assert st["supplier"]["enabled"] and st["supplier"]["usageToday"] == 7
    assert st["supplier"]["credentialConfigured"] is True
    print("status dashboard + masked config OK", st["version"])

    code, _, _ = req("/api/test/translate", {"text": "x", "source": "zh", "target": "en"}, cookie=cookie)
    assert code == 403, code  # CSRF required
    code, text, _ = req("/api/test/translate", {"text": "儿童玩具", "source": "zh", "target": "en"},
                        cookie=cookie, csrf=csrf)
    assert code == 200 and "[zh->en]" in text, text
    code, text, _ = req("/api/test/translate", {"text": "Kids toy", "source": "en", "target": "bn"},
                        cookie=cookie, csrf=csrf)
    assert code == 200 and "[en->bn]" in text, text
    code, _, _ = req("/api/test/translate", {"text": "x", "source": "fr", "target": "en"},
                     cookie=cookie, csrf=csrf)
    assert code == 400, code
    print("translation test zh-en/en-bn + CSRF OK")

    code, text, _ = req("/api/test/extract", {"url": "https://shop.example/p/1"},
                        cookie=cookie, csrf=csrf)
    assert code == 200 and json.loads(text)["title"] == "Mock product", text
    extract = json.loads(text)
    assert extract["image"] == extract["imageUrl"] == "https://img.example/p.jpg"
    assert extract["captureMethod"] == "patchright-element"
    assert extract["browserEngine"] == "patchright"
    assert extract["hasScreenshot"] is True
    assert "imageBase64" not in extract and "U0VDUkVULVNDUkVFTlNIT1Q" not in text
    code, _, _ = req("/api/test/extract", {"url": "file:///etc/passwd"}, cookie=cookie, csrf=csrf)
    assert code == 400, code
    print("extractor test OK")

    code, _, _ = req("/api/services/restart", {"service": "sshd"}, cookie=cookie, csrf=csrf)
    assert code == 400, code  # allowlist
    code, text, _ = req("/api/services/restart", {"service": "api"}, cookie=cookie, csrf=csrf)
    assert code in (200, 502, 503), (code, text)  # graceful where systemd/sudo absent
    print("restart allowlist + graceful handling OK", code)

    code, text, _ = req("/api/logs?service=api&lines=9999", cookie=cookie)
    logs = json.loads(text); assert code == 200 and len(logs["lines"]) <= 200, text[:200]
    assert "panel-test-worker-token" not in text
    code, _, _ = req("/api/logs?service=sshd", cookie=cookie); assert code == 400, code
    print("logs bounded/redacted OK, available =", logs["available"])

    code, text, _ = req("/api/update/check", {}, cookie=cookie, csrf=csrf)
    upd = json.loads(text)
    assert code == 200 and upd["latest"] == "9.9.9" and upd["updateAvailable"], text
    print("update check OK", upd["current"], "->", upd["latest"])
    print("PANEL_TEST_OK")
finally:
    proc.terminate()
    try: proc.wait(timeout=5)
    except Exception: proc.kill()
    mock.shutdown(); ver.shutdown()
