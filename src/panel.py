#!/usr/bin/env python3
"""ShopWorker worker panel — stdlib only, stateless, localhost-first.

Login uses PANEL_PASSWORD (or PANEL_TOKEN, falling back to WORKER_TOKEN).
Sessions are signed, expiring cookies (no server-side session store, so a
rebuilt worker needs no state). Secrets are never rendered: config is
whitelisted + masked, logs are bounded + redacted, and the worker token is
only ever sent server-side to the local translate/API services.

Bind defaults to 127.0.0.1 — reach it through an SSH tunnel:
  direct: http://<worker-ip>:8790 (PANEL_BIND=0.0.0.0) or SSH tunnel
"""
import hashlib, hmac, html, json, os, re, secrets, shutil, subprocess
import time, urllib.error, urllib.parse, urllib.request
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_SERVICES = {  # key -> (label, systemd unit, health port env, default port)
    "translate": ("Translation", "shop-worker-translate.service", "TRANSLATE_PORT", 5002),
    "api": ("API / extractor / supplier proxy", "shop-worker-api.service", "WORKER_API_PORT", 8788),
    "queue": ("Translation queue timer", "shop-worker-queue.timer", None, None),
    "panel": ("Worker panel", "shop-worker-panel.service", "PANEL_PORT", 8790),
}


def services():
    """Service map with optional unit-name overrides for existing installs
    (PANEL_UNIT_TRANSLATE / _API / _QUEUE / _PANEL)."""
    out = {}
    for key, (label, unit, port_env, port) in DEFAULT_SERVICES.items():
        out[key] = (label, os.environ.get(f"PANEL_UNIT_{key.upper()}") or unit, port_env, port)
    return out


def base_path():
    """Optional reverse-proxy prefix, e.g. /admin/worker-panel (no trailing /)."""
    b = (os.environ.get("PANEL_BASE_PATH") or "").strip()
    if not b or b == "/":
        return ""
    if not b.startswith("/"):
        b = "/" + b
    return b.rstrip("/")


def panel_url(path):
    return base_path() + path
SECRET_KEYS = ("WORKER_TOKEN", "PANEL_PASSWORD", "PANEL_TOKEN",
               "PANEL_SESSION_SECRET", "SUPPLIER_CREDENTIAL_VALUE")
CONFIG_KEYS = ("WORKER_BIND", "WORKER_API_PORT", "TRANSLATE_PORT", "PANEL_BIND",
               "PANEL_PORT", "PANEL_BASE_PATH", "WORKER_TIMEZONE", "MAIN_SITE_URL", "TRANSLATE_URL",
               "ENABLE_SUPPLIER_PROXY", "SUPPLIER_CREDENTIAL_PARAM",
               "SUPPLIER_DAILY_BUDGET", "PANEL_ALLOW_RESTART")
TRANSLATE_PAIRS = {("zh", "en"), ("en", "bn"), ("en", "zh"), ("bn", "en")}
_attempts = {}  # ip -> [timestamps]; in-memory only, disposable by design


def env(name, default=""):
    return os.environ.get(name, default) or default


def panel_secret():
    return env("PANEL_PASSWORD") or env("PANEL_TOKEN") or env("WORKER_TOKEN")


def version():
    for p in (env("PANEL_VERSION_FILE"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "VERSION"),
              "/opt/shop-worker/VERSION"):
        try:
            with open(p) as f:
                v = f.read().strip()
            if v:
                return v[:32]
        except Exception:
            pass
    return "unknown"


# ---------- redaction / masking ----------
def redact(text):
    if not isinstance(text, str):
        text = str(text)
    for key in SECRET_KEYS:  # exact configured secret values first
        val = os.environ.get(key, "")
        if len(val) >= 4:
            text = text.replace(val, "••••")
    text = re.sub(r"(?i)\b(token|password|passwd|secret|credential|userid|api[_-]?key|authorization)\b\s*[:=]\s*\S+",
                  r"\1=••••", text)
    text = re.sub(r"(https?://[^\s?]+)\?[^\s]*", r"\1?••••", text)  # URL queries
    text = re.sub(r"\b[0-9a-fA-F]{32,}\b", "••••", text)            # long hex
    text = re.sub(r"\b[A-Za-z0-9+/=_-]{40,}\b", "••••", text)       # long tokens
    return text


def masked_config():
    out = {}
    for k in CONFIG_KEYS:
        v = os.environ.get(k, "")
        out[k] = redact(v) if v else "(default)"
    for k in SECRET_KEYS:
        configured = bool(os.environ.get(k)) or (
            k == "SUPPLIER_CREDENTIAL_VALUE"
            and os.environ.get("SUPPLIER_CREDENTIAL_CONFIGURED") == "1")
        out[k] = "•••• configured" if configured else "not set"
    hosts = [h for h in env("SUPPLIER_ALLOWED_HOSTS").split(",") if h.strip()]
    out["SUPPLIER_ALLOWED_HOSTS"] = f"{len(hosts)} host(s) configured" if hosts else "none (proxy disabled)"
    return out


# ---------- system stats (Linux /proc, graceful elsewhere) ----------
def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except Exception:
        return ""


def cpu_percent(sample=0.12):
    def snap():
        parts = _read("/proc/stat").splitlines()
        if not parts:
            return None
        nums = [int(x) for x in parts[0].split()[1:]]
        return sum(nums), nums[3] + (nums[4] if len(nums) > 4 else 0)
    a = snap()
    if not a:
        return None
    time.sleep(sample)
    b = snap()
    if not b or b[0] == a[0]:
        return None
    return round(100.0 * (1 - (b[1] - a[1]) / (b[0] - a[0])), 1)


def system_stats():
    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, rest = line.partition(":")
        if rest.strip():
            mem[k] = int(rest.split()[0]) * 1024
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    try:
        du = shutil.disk_usage(env("PANEL_DISK_PATH", "/"))
        disk = {"total": du.total, "used": du.used, "free": du.free,
                "percent": round(100.0 * du.used / du.total, 1) if du.total else None}
    except Exception:
        disk = {"total": 0, "used": 0, "free": 0, "percent": None}
    up = _read("/proc/uptime").split()
    load = _read("/proc/loadavg").split()
    return {
        "cpuPercent": cpu_percent(),
        "cpuCount": os.cpu_count(),
        "load": [float(x) for x in load[:3]] if len(load) >= 3 else [],
        "memory": {"total": total, "available": avail, "used": max(total - avail, 0),
                   "percent": round(100.0 * (total - avail) / total, 1) if total else None},
        "disk": disk,
        "uptimeSeconds": int(float(up[0])) if up else None,
    }


# ---------- services ----------
def systemd_available():
    return bool(shutil.which("systemctl")) and os.path.isdir("/run/systemd/system")


def _run(args, timeout=5):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, str(e)


def http_json(url, body=None, timeout=8, token=True):
    headers = {"Content-Type": "application/json"}
    if token and env("WORKER_TOKEN"):
        headers["X-Worker-Token"] = env("WORKER_TOKEN")
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read(65536) or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(65536) or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": redact(str(e))[:200]}


def service_status():
    out = []
    for key, (label, unit, port_env, port) in services().items():
        state, source = "unknown", "none"
        if systemd_available():
            code, txt = _run(["systemctl", "is-active", unit], timeout=3)
            state, source = txt.strip().splitlines()[0] if txt.strip() else "unknown", "systemd"
        elif port:
            p = int(env(port_env, str(port)))
            code, _ = http_json(f"http://127.0.0.1:{p}/health", timeout=2, token=False)
            state, source = ("active" if code == 200 else "inactive"), "port-health"
        out.append({"key": key, "label": label, "unit": unit, "state": state, "source": source})
    return out


def restart_service(key):
    if key not in services():
        return 400, {"ok": False, "error": "unknown service (not in allowlist)"}
    if env("PANEL_ALLOW_RESTART", "1") == "0":
        return 403, {"ok": False, "error": "restart disabled by PANEL_ALLOW_RESTART=0"}
    if not systemd_available():
        return 503, {"ok": False, "error": "systemd not available here (Docker/non-systemd host); "
                                           "restart the container or service manually"}
    unit = services()[key][1]
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.(service|timer)", unit):
        return 400, {"ok": False, "error": "invalid configured unit name"}
    if key == "panel":
        # Restarting ourselves would kill this HTTP response (proxy 502),
        # so schedule it 1s out in a detached shell and reply first.
        try:
            subprocess.Popen(["/bin/sh", "-c",
                              f"sleep 1; sudo -n systemctl restart {unit} || "
                              f"systemctl restart {unit}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return 200, {"ok": True, "service": key, "unit": unit,
                         "message": "panel restarting; reload in a few seconds"}
        except Exception as e:
            return 502, {"ok": False, "error": redact(str(e))[:300]}
    # Scoped sudoers rule installed by install.sh allows exactly these units.
    code, txt = _run(["sudo", "-n", "systemctl", "restart", unit], timeout=30)
    if code != 0:
        code, txt = _run(["systemctl", "restart", unit], timeout=30)
    if code != 0:
        return 502, {"ok": False, "error": redact(txt.strip())[:300] or "restart failed"}
    return 200, {"ok": True, "service": key, "unit": unit}


def service_logs(key, lines):
    if key not in services():
        return 400, {"ok": False, "error": "unknown service (not in allowlist)"}
    lines = max(1, min(int(lines or 100), 200))
    if not (systemd_available() and shutil.which("journalctl")):
        return 200, {"ok": True, "available": False, "lines": [],
                     "message": "journald not available here (Docker/non-systemd host); "
                                "use your container/host log viewer"}
    code, txt = _run(["journalctl", "-u", services()[key][1], "-n", str(lines),
                      "--no-pager", "-o", "short-iso"], timeout=10)
    if code != 0:
        return 200, {"ok": True, "available": False, "lines": [],
                     "message": redact(txt.strip())[:300] or "logs unavailable"}
    return 200, {"ok": True, "available": True,
                 "lines": [redact(l)[:500] for l in txt.splitlines()[-lines:]]}


# ---------- supplier / health / update ----------
def supplier_status():
    hosts = [h for h in env("SUPPLIER_ALLOWED_HOSTS").split(",") if h.strip()]
    api = env("WORKER_API_URL", f"http://127.0.0.1:{env('WORKER_API_PORT', '8788')}")
    code, health = http_json(api.rstrip("/") + "/health", timeout=3, token=False)
    budget = env("SUPPLIER_DAILY_BUDGET")
    return {
        "enabled": env("ENABLE_SUPPLIER_PROXY", "1") != "0" and bool(hosts),
        "hostsConfigured": len(hosts),
        "credentialConfigured": bool(env("SUPPLIER_CREDENTIAL_VALUE")) or env("SUPPLIER_CREDENTIAL_CONFIGURED") == "1",
        "credentialParam": env("SUPPLIER_CREDENTIAL_PARAM", "userid"),
        "dailyBudget": int(budget) if budget.isdigit() else None,
        "budgetNote": None if budget.isdigit() else
            "budget is set by the main server per request (not stored on the worker)",
        "apiReachable": code == 200,
        "usageToday": health.get("today") if code == 200 else None,
        "callsByReason": health.get("calls") if code == 200 else None,
        "blocked": health.get("blocked") if code == 200 else None,
        "overflowCalls": health.get("overflowCalls") if code == 200 else None,
        "cacheHits": health.get("cacheHits") if code == 200 else None,
        "allowedHosts": ",".join(hosts),
        "overflowPerDay": env("SUPPLIER_SEARCH_OVERFLOW", "100"),
    }


def update_check():
    cur, url = version(), env("PANEL_UPDATE_URL")
    if not url:
        return {"ok": True, "configured": False, "current": cur,
                "message": "set PANEL_UPDATE_URL to a plain-text/JSON version file to enable checks; "
                           "updates are never applied automatically"}
    host = urllib.parse.urlparse(url).hostname or ""
    if not (url.startswith("https://") or host in ("127.0.0.1", "localhost")):
        return {"ok": False, "configured": True, "current": cur,
                "error": "PANEL_UPDATE_URL must be https (or localhost)"}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ShopWorker-panel"})
        with urllib.request.urlopen(req, timeout=6) as r:
            raw = r.read(4096).decode("utf-8", "replace").strip()
        try:
            latest = str(json.loads(raw).get("version", "")).strip()
        except Exception:
            latest = raw.split()[0] if raw.split() else ""
        latest = latest[:32]
        return {"ok": True, "configured": True, "current": cur, "latest": latest,
                "updateAvailable": bool(latest and latest != cur)}
    except Exception as e:
        return {"ok": False, "configured": True, "current": cur,
                "error": redact(str(e))[:200]}


def save_supplier_setup(body):
    """Save supplier API setup to the worker env file (mode 600).
    Credential is write-only: blank keeps the existing value, it is
    never returned. Restart API service to apply."""
    path = env("PANEL_ENV_FILE", "/etc/shop-worker/worker.env")
    hosts = [h.strip().lower() for h in str(body.get("allowedHosts", "")).split(",") if h.strip()]
    for h in hosts:
        if not re.fullmatch(r"[a-z0-9.-]+(?::\d{1,5})?", h):
            return 400, {"ok": False, "error": f"invalid host: {h[:60]}"}
    param = str(body.get("credentialParam", "userid")).strip() or "userid"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", param):
        return 400, {"ok": False, "error": "invalid credential parameter"}
    def num(name, lo, hi):
        v = str(body.get(name, "")).strip()
        return v if v.isdigit() and lo <= int(v) <= hi else None
    budget, overflow = num("dailyBudget", 0, 100000), num("overflow", 0, 10000)
    if budget is None or overflow is None:
        return 400, {"ok": False, "error": "daily budget / overflow must be numbers"}
    updates = {
        "ENABLE_SUPPLIER_PROXY": "0" if str(body.get("enabled")) == "0" else "1",
        "SUPPLIER_ALLOWED_HOSTS": ",".join(hosts),
        "SUPPLIER_CREDENTIAL_PARAM": param,
        "SUPPLIER_DAILY_BUDGET": budget,
        "SUPPLIER_SEARCH_OVERFLOW": overflow,
    }
    cred = str(body.get("credential", "")).strip()
    if cred:
        if len(cred) > 500 or any(c in cred for c in "\r\n"):
            return 400, {"ok": False, "error": "invalid credential"}
        updates["SUPPLIER_CREDENTIAL_VALUE"] = cred
        updates["SUPPLIER_CREDENTIAL_CONFIGURED"] = "1"
    try:
        lines = []
        if os.path.exists(path):
            with open(path) as f:
                lines = f.read().splitlines()
        seen = set()
        out = []
        for line in lines:
            k = line.split("=", 1)[0].strip() if "=" in line else ""
            if k in updates:
                out.append(f"{k}={updates[k]}"); seen.add(k)
            else:
                out.append(line)
        for k, v in updates.items():
            if k not in seen:
                out.append(f"{k}={v}")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        for k, v in updates.items():
            os.environ[k] = v
    except Exception as e:
        return 500, {"ok": False, "error": "could not save env file: " + redact(str(e))[:200]}
    code, obj = restart_service("api")
    return 200, {"ok": True, "saved": True, "apiRestarted": code == 200,
                 "credentialConfigured": bool(cred) or bool(env("SUPPLIER_CREDENTIAL_VALUE"))
                 or env("SUPPLIER_CREDENTIAL_CONFIGURED") == "1",
                 "hostsConfigured": len(hosts), "dailyBudget": int(budget),
                 "overflow": int(overflow)}


def save_env_updates(updates):
    path = env("PANEL_ENV_FILE", "/etc/shop-worker/worker.env")
    lines = []
    if os.path.exists(path):
        with open(path) as f:
            lines = f.read().splitlines()
    seen, out = set(), []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line else ""
        if k in updates:
            out.append(f"{k}={updates[k]}"); seen.add(k)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o660)
    os.replace(tmp, path)
    for k, v in updates.items():
        os.environ[k] = v


def save_main_setup(body):
    url = str(body.get("mainUrl", "")).strip().rstrip("/")
    if url and urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return 400, {"ok": False, "error": "main URL must start http:// or https://"}
    ssh = str(body.get("mainSsh", "")).strip()
    if ssh and not re.fullmatch(r"[A-Za-z0-9.-]{1,120}", ssh):
        return 400, {"ok": False, "error": "invalid main SSH host"}
    updates = {"MAIN_SITE_URL": url, "MAIN_SSH_HOST": ssh}
    token = str(body.get("workerToken", "")).strip()
    if token:
        if len(token) < 16 or len(token) > 500 or any(c in token for c in "\r\n "):
            return 400, {"ok": False, "error": "worker token must be 16+ chars, no spaces"}
        updates["WORKER_TOKEN"] = token
    try:
        save_env_updates(updates)
    except Exception as e:
        return 500, {"ok": False, "error": redact(str(e))[:200]}
    return 200, {"ok": True, "saved": True, "mainUrl": url, "mainSshHost": ssh,
                 "tokenConfigured": bool(env("WORKER_TOKEN")),
                 "note": "put the same worker token in main server admin; "
                         "main connects via SSH tunnel/private link"}


def test_main_connection():
    url = env("MAIN_SITE_URL")
    if not url:
        return {"ok": False, "error": "main website URL not set yet"}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ShopWorker-panel"})
        with urllib.request.urlopen(req, timeout=8) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:
        return {"ok": False, "mainUrl": url, "error": redact(str(e))[:200]}
    return {"ok": code < 500, "mainUrl": url, "httpStatus": code,
            "tokenConfigured": bool(env("WORKER_TOKEN")),
            "mainSshHost": env("MAIN_SSH_HOST") or None,
            "note": "website reachable; tunnel/token verified from main server side"}


# ---------- sessions (signed cookie, stateless) ----------
def _sign(msg):
    key = hashlib.sha256((env("PANEL_SESSION_SECRET") or panel_secret()).encode()).digest()
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def make_session():
    exp = int(time.time()) + int(env("PANEL_SESSION_HOURS", "12")) * 3600
    payload = f"{exp}.{secrets.token_hex(8)}"
    return f"{payload}.{_sign(payload)}"


def valid_session(value):
    try:
        exp, nonce, sig = value.split(".")
        return int(exp) > time.time() and hmac.compare_digest(sig, _sign(f"{exp}.{nonce}"))
    except Exception:
        return False


def csrf_token(session):
    return _sign("csrf." + session)[:32]


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ShopWorker Panel</title><style>
:root{--bg:#f4f6f8;--card:#fff;--ink:#17202a;--mut:#64748b;--acc:#0f766e;--bad:#b91c1c;--line:#e2e8f0}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{background:#0b2530;color:#fff;padding:14px 20px;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
header b{font-size:18px}main{max-width:1080px;margin:18px auto;padding:0 14px;display:grid;gap:14px;
grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.card h2{margin:0 0 10px;font-size:16px}.wide{grid-column:1/-1}
.bar{height:8px;background:var(--line);border-radius:99px;overflow:hidden}.bar i{display:block;height:100%;background:var(--acc)}
table{width:100%;border-collapse:collapse}td,th{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
.mut{color:var(--mut)}.ok{color:var(--acc);font-weight:600}.bad{color:var(--bad);font-weight:600}
button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:8px 14px;cursor:pointer}
button.ghost{background:#e2e8f0;color:var(--ink)}input,select,textarea{width:100%;padding:9px;border:1px solid var(--line);border-radius:8px;margin:4px 0 10px}
pre{background:#0b2530;color:#d7f0ea;padding:12px;border-radius:8px;overflow:auto;max-height:320px;white-space:pre-wrap;word-break:break-word}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.row>*{flex:1}.login{max-width:380px;margin:12vh auto}
</style></head><body>__BODY__</body></html>"""

LOGIN = """<div class="card login"><h2>ShopWorker Panel</h2>
<p class="mut">Worker admin — localhost / SSH tunnel only.</p>__ERR__
<form method="post" action="__BASE__/login"><label>Panel password
<input type="password" name="password" autocomplete="current-password" required autofocus></label>
<button style="width:100%">Log in</button></form></div>"""

DASH = """<header><b>ShopWorker Panel</b><span id="ver" class="mut" style="color:#bcd"></span>
<form method="post" action="__BASE__/logout"><input type="hidden" name="csrf" value="__CSRF__">
<button class="ghost">Log out</button></form></header><main>
<section class="card"><h2>System</h2><div id="sys" class="mut">Loading…</div></section>
<section class="card"><h2>Services</h2><div id="svc" class="mut">Loading…</div></section>
<section class="card"><h2>Supplier proxy</h2><div id="sup" class="mut">Loading…</div></section>
<section class="card"><h2>1688 / Supplier API Setup</h2>
<label>Enable supplier API <select id="apiEnabled"><option value="1">Enabled</option><option value="0">Disabled</option></select></label>
<label>API userid / credential <input id="apiCred" type="password" placeholder="•••• configured — leave blank to keep" autocomplete="off"></label>
<label>Credential parameter <input id="apiParam" value="userid"></label>
<label>Allowed API hosts (comma separated) <input id="apiHosts" placeholder="api.example.com"></label>
<label>Daily budget (calls) <input id="apiBudget" type="number" min="0" max="100000"></label>
<label>Search overflow / day <input id="apiOverflow" type="number" min="0" max="10000"></label>
<div class="row"><button onclick="saveApi()">Save API setup</button>
<button class="ghost" onclick="testApi()">Test connection</button></div>
<pre id="apiOut" hidden></pre></section>
<section class="card"><h2>Main Server Connection</h2>
<label>Main website URL <input id="mainUrl" placeholder="https://your-shop.com"></label>
<label>Worker token (shared with main server) <input id="mainToken" type="password" placeholder="•••• configured — leave blank to keep" autocomplete="off"></label>
<label>Main server SSH host (for tunnel) <input id="mainSsh" placeholder="main-server-ip"></label>
<div class="row"><button onclick="saveMain()">Save connection</button>
<button class="ghost" onclick="testMain()">Test connection</button></div>
<p class="mut">Main server connects to this worker by SSH tunnel / private link using the worker token. Save same token in main server admin.</p>
<pre id="mainOut" hidden></pre></section>
<section class="card"><h2>Health &amp; update</h2><div id="upd" class="mut">Loading…</div>
<p><button onclick="checkUpdate()">Check for update</button></p><pre id="updOut" hidden></pre></section>
<section class="card"><h2>Translation test</h2>
<div class="row"><select id="pair"><option value="zh-en">Chinese → English</option>
<option value="en-bn">English → Bangla</option><option value="en-zh">English → Chinese</option>
<option value="bn-en">Bangla → English</option></select></div>
<textarea id="ttext" rows="3" maxlength="500" placeholder="Text to translate"></textarea>
<button onclick="testTranslate()">Translate</button><pre id="tout" hidden></pre></section>
<section class="card"><h2>External link extractor test</h2>
<input id="eurl" type="url" placeholder="https://shop.example/product/1">
<button onclick="testExtract()">Extract photo / title</button><pre id="eout" hidden></pre></section>
<section class="card wide"><h2>API Documentation</h2>
<p class="mut">Main server calls worker services with header <code>X-Worker-Token: &lt;worker token&gt;</code>. Get token: main Admin → API Settings → Worker server → Show worker token.</p>
<table>
<tr><th>Service</th><th>Endpoint</th><th>Method / Body</th><th>Response</th></tr>
<tr><td>Translation health</td><td><code>http://127.0.0.1:5002/health</code></td><td>GET</td><td><code>{ok:true}</code></td></tr>
<tr><td>Translate batch</td><td><code>http://127.0.0.1:5002/translate</code></td><td>POST <code>{q:["玩具"],source:"zh",target:"en"}</code> · pairs zh-en, en-bn, en-zh, bn-en · batch 10 recommended</td><td><code>{translatedText:["Toy"]}</code></td></tr>
<tr><td>Worker API health</td><td><code>http://127.0.0.1:8788/health</code></td><td>GET</td><td>usage today, calls by reason, blocked, overflow</td></tr>
<tr><td>External link extract</td><td><code>http://127.0.0.1:8788/extract-product</code></td><td>POST <code>{url:"https://shop.example/product/1"}</code></td><td><code>{ok,image,title,slugTitle}</code> or errorCode blocked/timeout/invalid</td></tr>
<tr><td>Supplier proxy</td><td><code>http://127.0.0.1:8788/proxy</code></td><td>POST supplier request + reason; credential added server-side, budget/search-priority enforced</td><td>supplier JSON; 403 disabled/host, 429 budget</td></tr>
<tr><td>Panel health</td><td><code>http://&lt;worker-ip&gt;:8790/health</code></td><td>GET, no login</td><td><code>{ok,service:"panel",version}</code></td></tr>
</table>
<p class="mut">Connection: main server opens SSH tunnel to worker ports 5002/8788 (localhost only), panel 8790 direct IP. Errors: 401 wrong/missing token, 403 supplier disabled or host not allowed, 429 budget/rate limit, 502 service down. Worker is stateless — main server caches all results.</p>
<pre>curl -X POST http://127.0.0.1:5002/translate \
  -H "X-Worker-Token: &lt;token&gt;" -H "Content-Type: application/json" \
  -d '{"q":["儿童玩具"],"source":"zh","target":"en"}'</pre></section>
<section class="card wide"><h2>Logs <span class="mut">(bounded, redacted)</span></h2>
<div class="row"><select id="lsvc"><option value="translate">Translation</option>
<option value="api">API / extractor / supplier</option><option value="queue">Queue timer</option>
<option value="panel">Panel</option></select>
<select id="llines"><option>50</option><option selected>100</option><option>200</option></select>
<button onclick="loadLogs()">Load logs</button></div><pre id="lout" hidden></pre></section>
<section class="card wide"><h2>Configuration <span class="mut">(masked)</span></h2><div id="cfg" class="mut">Loading…</div></section>
</main><script>
const CSRF="__CSRF__";const BASE="__BASE__";
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=n=>n==null?"—":(n/1073741824).toFixed(2)+" GB";
const bar=p=>p==null?"—":`<div class="bar"><i style="width:${Math.min(p,100)}%"></i></div>${p}%`;
async function api(path,body){const r=await fetch(BASE+path,body?{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":CSRF},body:JSON.stringify(body)}:{});return[r.status,await r.json().catch(()=>({}))]}
function show(id,obj){const e=document.getElementById(id);e.hidden=false;e.textContent=typeof obj==="string"?obj:JSON.stringify(obj,null,2)}
async function load(){const[c,s]=await api("/api/status");if(c!==200){location.href=BASE+"/login";return}
document.getElementById("ver").textContent="v"+s.version+" · stateless worker";
const y=s.system;document.getElementById("sys").innerHTML=
`<table><tr><td>CPU (${y.cpuCount??"—"} cores)</td><td>${bar(y.cpuPercent)}</td></tr>
<tr><td>Load</td><td>${esc(y.load.join(" / ")||"—")}</td></tr>
<tr><td>RAM</td><td>${bar(y.memory.percent)}<br>${fmt(y.memory.used)} / ${fmt(y.memory.total)}</td></tr>
<tr><td>Disk</td><td>${bar(y.disk.percent)}<br>${fmt(y.disk.used)} / ${fmt(y.disk.total)}</td></tr>
<tr><td>Uptime</td><td>${y.uptimeSeconds==null?"—":Math.floor(y.uptimeSeconds/86400)+"d "+Math.floor(y.uptimeSeconds%86400/3600)+"h "+Math.floor(y.uptimeSeconds%3600/60)+"m"}</td></tr></table>`;
document.getElementById("svc").innerHTML="<table>"+s.services.map(v=>
`<tr><td>${esc(v.label)}<br><span class="mut">${esc(v.unit)} · ${esc(v.source)}</span></td>
<td class="${v.state==="active"?"ok":"bad"}">${esc(v.state)}</td>
<td><button class="ghost" onclick="restartSvc('${v.key}')">Restart</button></td></tr>`).join("")+"</table>";
const u=s.supplier;document.getElementById("sup").innerHTML=
`<table><tr><td>Status</td><td class="${u.enabled?"ok":"bad"}">${u.enabled?"enabled":"disabled / not configured"}</td></tr>
<tr><td>Hosts / credential</td><td>${u.hostsConfigured} host(s) · credential ${u.credentialConfigured?"•••• configured":"not set"}</td></tr>
<tr><td>Daily budget</td><td>${u.dailyBudget??esc(u.budgetNote)}</td></tr>
<tr><td>Usage today</td><td>${u.usageToday??"—"} (blocked ${u.blocked??"—"}, overflow ${u.overflowCalls??"—"})</td></tr>
<tr><td>Calls by reason</td><td>${esc(JSON.stringify(u.callsByReason??{}))}</td></tr></table>`;
document.getElementById("apiEnabled").value=u.enabled?"1":"0";
document.getElementById("apiParam").value=u.credentialParam||"userid";
document.getElementById("apiHosts").value=u.allowedHosts||"";
document.getElementById("apiBudget").value=u.dailyBudget??300;
document.getElementById("apiOverflow").value=u.overflowPerDay??100;
document.getElementById("mainUrl").value=s.main?.url||"";
document.getElementById("mainSsh").value=s.main?.sshHost||"";
document.getElementById("upd").innerHTML=`Version <b>${esc(s.version)}</b> · API ${s.supplier.apiReachable?'<span class="ok">reachable</span>':'<span class="bad">unreachable</span>'}`;
document.getElementById("cfg").innerHTML="<table>"+Object.entries(s.config).map(([k,v])=>
`<tr><td><code>${esc(k)}</code></td><td>${esc(v)}</td></tr>`).join("")+"</table>"}
async function restartSvc(k){if(!confirm("Restart "+k+"?"))return;const[c,r]=await api("/api/services/restart",{service:k});alert(r.ok?"Restarted "+k:(r.error||"Failed"));load()}
async function testTranslate(){const[a,b]=document.getElementById("pair").value.split("-");
const[c,r]=await api("/api/test/translate",{text:document.getElementById("ttext").value,source:a,target:b});show("tout",r)}
async function testExtract(){const[c,r]=await api("/api/test/extract",{url:document.getElementById("eurl").value});show("eout",r)}
async function loadLogs(){const s=document.getElementById("lsvc").value,n=document.getElementById("llines").value;
const r=await fetch(`${BASE}/api/logs?service=${s}&lines=${n}`);const j=await r.json();
show("lout",j.available?j.lines.join("\\n"):(j.message||j.error||"unavailable"))}
async function checkUpdate(){const[c,r]=await api("/api/update/check",{});show("updOut",r)}
async function saveApi(){const[c,r]=await api("/api/supplier/setup",{enabled:document.getElementById("apiEnabled").value,credential:document.getElementById("apiCred").value,credentialParam:document.getElementById("apiParam").value,allowedHosts:document.getElementById("apiHosts").value,dailyBudget:document.getElementById("apiBudget").value,overflow:document.getElementById("apiOverflow").value});show("apiOut",r);document.getElementById("apiCred").value="";load()}
async function testApi(){const[c,r]=await api("/api/supplier/test",{});show("apiOut",r)}
async function saveMain(){const[c,r]=await api("/api/main/setup",{mainUrl:document.getElementById("mainUrl").value,workerToken:document.getElementById("mainToken").value,mainSsh:document.getElementById("mainSsh").value});show("mainOut",r);document.getElementById("mainToken").value="";load()}
async function testMain(){const[c,r]=await api("/api/main/test",{});show("mainOut",r)}
load();setInterval(load,30000);
</script>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "ShopWorkerPanel"
    sys_version = ""

    def log_message(self, *a):
        pass  # never log paths/queries (may carry user input)

    def send_body(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json" else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'; "
                         "img-src https: data:; form-action 'self'; base-uri 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def session(self):
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        m = jar.get("sw_session")
        return m.value if m and valid_session(m.value) else None

    def authed(self):
        return bool(panel_secret()) and self.session() is not None

    def csrf_ok(self, body):
        s = self.session()
        given = self.headers.get("X-CSRF-Token") or (body or {}).get("csrf", "")
        return bool(s) and hmac.compare_digest(str(given), csrf_token(s))

    def route_path(self):
        path = urllib.parse.urlparse(self.path).path
        base = base_path()
        if base:
            if path == base:
                return "/"
            if path.startswith(base + "/"):
                return path[len(base):]
            return None
        return path

    def client_ip(self):
        if env("PANEL_TRUST_PROXY") == "1":
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff[:64]
        return self.client_address[0]

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 16384:
            return None
        raw = self.rfile.read(n) if n else b""
        if "application/json" in (self.headers.get("Content-Type") or ""):
            try:
                return json.loads(raw or b"{}")
            except Exception:
                return None
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", "replace")).items()}

    def redirect(self, to, extra=None):
        self.send_body(303, b"", "text/html", {"Location": to, **(extra or {})})

    def do_GET(self):
        path = self.route_path()
        if path is None:
            return self.send_body(404, {"ok": False, "error": "not found"})
        if path == "/health":
            self.send_body(200, {"ok": True, "service": "panel", "version": version(),
                                 "stateless": True, "configured": bool(panel_secret())})
        elif path in ("/", "/login"):
            if self.authed():
                self.send_body(200, PAGE.replace("__BODY__", DASH.replace("__BASE__", base_path()).replace(
                    "__CSRF__", csrf_token(self.session()))), "text/html")
            elif not panel_secret():
                self.send_body(503, PAGE.replace("__BODY__",
                    '<div class="card login"><h2>Panel not configured</h2><p class="mut">'
                    "Set PANEL_PASSWORD (or WORKER_TOKEN) in the worker env file, then restart "
                    "the panel service.</p></div>"), "text/html")
            else:
                self.send_body(200, PAGE.replace("__BODY__", LOGIN.replace("__BASE__", base_path()).replace("__ERR__", "")), "text/html")
        elif path == "/api/status":
            if not self.authed():
                return self.send_body(401, {"ok": False, "error": "login required"})
            self.send_body(200, {"ok": True, "version": version(), "system": system_stats(),
                                 "services": service_status(), "supplier": supplier_status(),
                                 "main": {"url": env("MAIN_SITE_URL"),
                                          "sshHost": env("MAIN_SSH_HOST"),
                                          "tokenConfigured": bool(env("WORKER_TOKEN"))},
                                 "config": masked_config()})
        elif path == "/api/logs":
            if not self.authed():
                return self.send_body(401, {"ok": False, "error": "login required"})
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                lines = int(q.get("lines", ["100"])[0])
            except Exception:
                lines = 100
            code, obj = service_logs(q.get("service", ["api"])[0], lines)
            self.send_body(code, obj)
        else:
            self.send_body(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self.route_path()
        if path is None:
            return self.send_body(404, {"ok": False, "error": "not found"})
        body = self.read_body()
        if body is None:
            return self.send_body(400, {"ok": False, "error": "bad request body"})
        if path == "/login":
            ip = self.client_ip()
            now = time.time()
            hits = [t for t in _attempts.get(ip, []) if now - t < 300]
            if len(hits) >= 10:
                return self.send_body(429, PAGE.replace("__BODY__", LOGIN.replace("__BASE__", base_path()).replace(
                    "__ERR__", '<p class="bad">Too many attempts — wait 5 minutes.</p>')), "text/html")
            given = str(body.get("password", ""))
            if panel_secret() and hmac.compare_digest(given, panel_secret()):
                _attempts.pop(ip, None)
                secure = "; Secure" if env("PANEL_COOKIE_SECURE") == "1" else ""
                cookie = (f"sw_session={make_session()}; Path={base_path() or '/'}; HttpOnly; "
                          f"SameSite=Strict; Max-Age={int(env('PANEL_SESSION_HOURS', '12')) * 3600}{secure}")
                return self.redirect(panel_url("/"), {"Set-Cookie": cookie})
            hits.append(now)
            _attempts[ip] = hits
            return self.send_body(401, PAGE.replace("__BODY__", LOGIN.replace("__BASE__", base_path()).replace(
                "__ERR__", '<p class="bad">Wrong password.</p>')), "text/html")
        if not self.authed():
            return self.send_body(401, {"ok": False, "error": "login required"})
        if not self.csrf_ok(body):
            return self.send_body(403, {"ok": False, "error": "bad CSRF token"})
        if path == "/logout":
            return self.redirect(panel_url("/login"), {"Set-Cookie":
                f"sw_session=; Path={base_path() or '/'}; HttpOnly; SameSite=Strict; Max-Age=0"})
        if path == "/api/services/restart":
            code, obj = restart_service(str(body.get("service", "")))
            return self.send_body(code, obj)
        if path == "/api/test/translate":
            text = str(body.get("text", "")).strip()[:500]
            pair = (str(body.get("source", "")), str(body.get("target", "")))
            if not text or pair not in TRANSLATE_PAIRS:
                return self.send_body(400, {"ok": False, "error": "text and a zh-en / en-bn pair required"})
            base = env("TRANSLATE_URL", f"http://127.0.0.1:{env('TRANSLATE_PORT', '5002')}")
            code, obj = http_json(base.rstrip("/") + "/translate",
                                  {"q": [text], "source": pair[0], "target": pair[1]}, timeout=20)
            if code != 200:
                return self.send_body(502, {"ok": False, "error": "translation service unavailable",
                                            "detail": redact(str(obj.get("error", "")))[:200]})
            out = obj.get("translatedText")
            return self.send_body(200, {"ok": True, "source": pair[0], "target": pair[1],
                                        "translatedText": out[0] if isinstance(out, list) and out else out})
        if path == "/api/test/extract":
            url = str(body.get("url", "")).strip()
            if len(url) > 2048 or urllib.parse.urlparse(url).scheme not in ("http", "https"):
                return self.send_body(400, {"ok": False, "errorCode": "invalid",
                                            "error": "http(s) product URL required"})
            base = env("WORKER_API_URL", f"http://127.0.0.1:{env('WORKER_API_PORT', '8788')}")
            code, obj = http_json(base.rstrip("/") + "/extract-product", {"url": url}, timeout=25)
            if code == 0:
                return self.send_body(502, {"ok": False, "error": "API service unavailable"})
            keep = {k: obj.get(k) for k in ("ok", "image", "title", "slugTitle", "errorCode")
                    if obj.get(k) is not None}
            return self.send_body(200, keep or {"ok": False, "errorCode": "timeout"})
        if path == "/api/update/check":
            return self.send_body(200, update_check())
        if path == "/api/supplier/setup":
            code, obj = save_supplier_setup(body)
            return self.send_body(code, obj)
        if path == "/api/main/setup":
            code, obj = save_main_setup(body)
            return self.send_body(code, obj)
        if path == "/api/main/test":
            return self.send_body(200, test_main_connection())
        if path == "/api/supplier/test":
            st = supplier_status()
            return self.send_body(200, {"ok": bool(st["apiReachable"]),
                "apiReachable": st["apiReachable"], "enabled": st["enabled"],
                "credentialConfigured": st["credentialConfigured"],
                "hostsConfigured": st["hostsConfigured"],
                "usageToday": st["usageToday"],
                "note": "proxy health only — no supplier call spent"})
        return self.send_body(404, {"ok": False, "error": "not found"})


def main():
    bind = env("PANEL_BIND", "127.0.0.1")
    port = int(env("PANEL_PORT", "8790"))
    if not panel_secret():
        print("[panel] WARNING: no PANEL_PASSWORD/PANEL_TOKEN/WORKER_TOKEN set — login disabled (fail-closed)", flush=True)
    print(f"[panel] listening {bind}:{port} (use SSH tunnel; do not expose publicly)", flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
