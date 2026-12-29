#!/usr/bin/env python3
"""ShopWorker worker panel — stdlib only, stateless, localhost-first.

Login uses PANEL_EMAIL + PANEL_PASSWORD when PANEL_EMAIL is set;
password-only (PANEL_PASSWORD/PANEL_TOKEN/WORKER_TOKEN) otherwise.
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
               "PANEL_SESSION_SECRET", "SUPPLIER_CREDENTIAL_VALUE",
               "CLOAKBROWSER_LICENSE_KEY", "CLOAK_PROXY", "BROWSER_PROXY")
CONFIG_KEYS = ("PANEL_EMAIL", "WORKER_BIND", "WORKER_API_PORT", "TRANSLATE_PORT", "PANEL_BIND",
               "PANEL_PORT", "PANEL_BASE_PATH", "WORKER_TIMEZONE", "MAIN_SITE_URL", "TRANSLATE_URL",
               "ENABLE_SUPPLIER_PROXY", "SUPPLIER_CREDENTIAL_PARAM",
               "SUPPLIER_DAILY_BUDGET", "PANEL_ALLOW_RESTART",
               "BROWSER_ENGINE", "ENABLE_BROWSER_FALLBACK",
               "BROWSER_HEADLESS", "BROWSER_TIMEOUT_S",
               "BROWSER_LOCALE", "BROWSER_TIMEZONE", "BROWSER_HUMANIZE",
               "PATCHRIGHT_CHANNEL", "PATCHRIGHT_PROFILE_DIR",
               "CAMOUCAT_PROFILE_DIR",
               "ENABLE_CLOAK_FALLBACK", "CLOAK_HEADLESS",
               "CLOAK_HUMANIZE", "CLOAK_TIMEOUT_S")
TRANSLATE_PAIRS = {("zh", "en"), ("en", "bn"), ("en", "zh"), ("bn", "en")}
_attempts = {}  # ip -> [timestamps]; in-memory only, disposable by design


def env(name, default=""):
    return os.environ.get(name, default) or default


def panel_secret():
    return env("PANEL_PASSWORD") or env("PANEL_TOKEN") or env("WORKER_TOKEN")


def panel_email():
    return env("PANEL_EMAIL").strip().lower()


def login_page(err=""):
    email_field = ""
    if panel_email():
        email_field = ('<label>Email<input type="email" name="email" '
                       'autocomplete="username" required autofocus></label>')
    return PAGE.replace("__BODY__", LOGIN.replace("__BASE__", base_path())
                        .replace("__EMAIL_FIELD__", email_field)
                        .replace("__ERR__", err))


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
    text = re.sub(r"(?i)\b(token|password|passwd|secret|credential|userid|api[_-]?key|license[_-]?key|authorization)\b\s*[:=]\s*\S+",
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


def http_json(url, body=None, timeout=8, token=True, max_bytes=65536):
    headers = {"Content-Type": "application/json"}
    if token and env("WORKER_TOKEN"):
        headers["X-Worker-Token"] = env("WORKER_TOKEN")
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read(max_bytes) or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(max_bytes) or b"{}")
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
    if token:
        restart_service("translate"); restart_service("api")
    return 200, {"ok": True, "saved": True, "mainUrl": url, "mainSshHost": ssh,
                 "tokenConfigured": bool(env("WORKER_TOKEN")),
                 "note": "put the same worker token in main server admin; "
                         "main connects via SSH tunnel/private link"}


def test_main_connection(body=None):
    url = str((body or {}).get("mainUrl", "")).strip().rstrip("/") or env("MAIN_SITE_URL")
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
:root{--bg:#eef3f1;--card:#fff;--ink:#12211b;--mut:#5b6f66;--acc:#059669;--accd:#064e3b;
--side:#052e22;--side2:#07392a;--org:#ea580c;--bad:#b91c1c;--line:#dce6e0;--soft:#e7f4ee;
--shadow:0 1px 2px rgba(6,40,28,.06),0 8px 24px -12px rgba(6,40,28,.18);--r:14px}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--ink)}
a{color:var(--accd)}:focus-visible{outline:3px solid #f59e0b;outline-offset:2px;border-radius:6px}
.shell{display:grid;grid-template-columns:232px minmax(0,1fr);min-height:100vh}
aside{background:linear-gradient(180deg,var(--side),var(--side2));color:#d9efe4;padding:20px 14px;
position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:18px}
.logo{display:flex;gap:10px;align-items:center;padding:2px 6px}
.tile{width:40px;height:40px;border-radius:11px;background:var(--acc);position:relative;flex:none;
display:grid;place-items:center;color:#fff;font-weight:800;font-size:20px}
.tile i{position:absolute;right:-3px;top:-3px;width:12px;height:12px;border-radius:50%;background:var(--org);border:2px solid var(--side)}
.logo b{color:#fff;font-size:17px;letter-spacing:.2px;display:block;line-height:1.15}
.logo span{font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:#8fc7ae}
nav{display:grid;gap:2px}nav a{color:#c9e6d8;text-decoration:none;padding:10px 12px;border-radius:9px;
display:flex;gap:10px;align-items:center;font-weight:550;min-height:44px}
nav a:hover{background:rgba(255,255,255,.08);color:#fff}
nav a svg{width:18px;height:18px;flex:none;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.sidefoot{margin-top:auto;font-size:12.5px;color:#8fc7ae;padding:10px 12px;border-top:1px solid rgba(255,255,255,.12)}
.wrap{min-width:0;display:flex;flex-direction:column}
header{position:sticky;top:0;z-index:5;background:rgba(255,255,255,.92);backdrop-filter:blur(8px);
border-bottom:1px solid var(--line);padding:12px 22px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
header h1{font-size:19px;margin:0}header .sub{color:var(--mut);font-size:13px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:5px 12px;border-radius:99px;font-size:13px;font-weight:650;background:var(--soft);color:var(--accd)}
.pill i{width:9px;height:9px;border-radius:50%;background:var(--acc)}
.pill.off{background:#fdecec;color:var(--bad)}.pill.off i{background:var(--bad)}
header form{margin-left:auto}
main{padding:20px 22px 34px;display:grid;gap:16px;grid-template-columns:repeat(12,minmax(0,1fr));max-width:1440px;width:100%;margin:0 auto}
.stats{grid-column:1/-1;display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(180px,1fr))}
.stat{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:16px;box-shadow:var(--shadow)}
.stat .lab{font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.stat .big{font-size:27px;font-weight:780;line-height:1.2;margin:4px 0 2px}
.stat .det{color:var(--mut);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px;box-shadow:var(--shadow);grid-column:span 6;min-width:0}
.card.wide{grid-column:1/-1}.card h2{margin:0 0 4px;font-size:16.5px}
.card .hint{color:var(--mut);font-size:13.5px;margin:0 0 12px}
.bar{height:8px;background:#e3ede8;border-radius:99px;overflow:hidden;margin:8px 0 4px}
.bar i{display:block;height:100%;background:linear-gradient(90deg,var(--acc),#10b981);border-radius:99px;transition:width .5s ease}
table{width:100%;border-collapse:collapse}td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;word-break:break-word}
th{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut)}
tr:last-child td{border-bottom:0}
.mut{color:var(--mut)}.ok{color:var(--acc);font-weight:650}.bad{color:var(--bad);font-weight:650}
.badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;font-size:12.5px;font-weight:700;background:var(--soft);color:var(--accd)}
.badge i{width:8px;height:8px;border-radius:50%;background:var(--acc)}
.badge.off{background:#fdecec;color:var(--bad)}.badge.off i{background:var(--bad)}
button{background:var(--acc);color:#fff;border:0;border-radius:9px;padding:10px 16px;cursor:pointer;
font:600 14.5px system-ui,sans-serif;min-height:44px;transition:background .15s,transform .15s}
button:hover{background:#047857}button:active{transform:translateY(1px)}
button.ghost{background:#edf3f0;color:var(--accd)}button.ghost:hover{background:#ddebe3}
button.org{background:var(--org)}button.org:hover{background:#c2410c}
label{display:block;font-weight:600;font-size:13.5px;margin:10px 0 0}
input,select,textarea{width:100%;padding:10px 12px;border:1.5px solid var(--line);border-radius:9px;
margin:5px 0 2px;font:15px system-ui,sans-serif;background:#fbfdfc;color:var(--ink);min-height:44px}
input:focus,select:focus,textarea:focus{border-color:var(--acc);outline:none;box-shadow:0 0 0 3px rgba(5,150,105,.18)}
pre{background:#06231a;color:#c9f2df;padding:14px;border-radius:10px;overflow:auto;max-height:340px;
white-space:pre-wrap;word-break:break-word;font:13px/1.55 ui-monospace,Consolas,monospace}
code{font:13px ui-monospace,Consolas,monospace;background:#eef5f1;padding:1px 5px;border-radius:5px;word-break:break-all}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end;margin-top:12px}.row>*{flex:1;min-width:140px}
.tablewrap{overflow-x:auto}
.loginwrap{min-height:100vh;display:grid;place-items:center;padding:18px;
background:radial-gradient(900px 500px at 20% -10%,#0a5c40,transparent),linear-gradient(160deg,var(--side),#0a3d2c)}
.login{width:min(400px,100%);background:#fff;border-radius:18px;padding:30px;box-shadow:0 24px 60px -20px rgba(0,0,0,.5)}
.login h2{margin:14px 0 4px;font-size:22px}.login button{width:100%;margin-top:16px}
@media(max-width:1020px){.card{grid-column:1/-1}}
@media(max-width:820px){.shell{grid-template-columns:minmax(0,1fr)}
aside{position:static;height:auto;padding:14px;min-width:0;overflow:hidden}
nav{display:flex;overflow-x:auto;padding-bottom:4px;max-width:100%}nav a{white-space:nowrap}
.sidefoot{display:none}main{padding:16px 14px 28px}header{padding:12px 14px}
header h1{font-size:17px}.pill{order:3}header form{margin-left:auto}
.stats{grid-template-columns:repeat(2,minmax(0,1fr))}
.stat .big{font-size:22px}.card{padding:16px}
td,th{padding:8px 3px}button{padding:9px 12px}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}
</style></head><body>__BODY__</body></html>"""

LOGIN = """<div class="loginwrap"><div class="login">
<div class="logo"><div class="tile">S<i></i></div><div><b style="color:#12211b">ShopWorker</b>
<span style="color:#5b6f66">Worker Panel</span></div></div>
<h2>Welcome back</h2><p class="mut">Sign in to manage this worker server.</p>__ERR__
<form method="post" action="__BASE__/login">__EMAIL_FIELD__<label>Panel password
<input type="password" name="password" autocomplete="current-password" required></label>
<button>Log in</button></form></div></div>"""

NAVICON = {
 "grid": '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>',
 "svc": '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/></svg>',
 "key": '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="15" r="4.5"/><path d="M11.5 11.5 20 3M16 7l3 3"/></svg>',
 "link": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>',
 "tool": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14.7 6.3a4.5 4.5 0 0 0-6 6L3 18v3h3l5.7-5.7a4.5 4.5 0 0 0 6-6L14 13l-3-3 3.7-3.7z"/></svg>',
 "doc": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 2h9l5 5v15H6z"/><path d="M14 2v6h6M9 13h6M9 17h6"/></svg>',
 "log": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h10"/></svg>',
 "cfg": '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3.2"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M19.1 4.9 17 7M7 17l-2.1 2.1"/></svg>',
}

DASH = """<div class="shell">
<aside>
<div class="logo"><div class="tile">S<i></i></div><div><b>ShopWorker</b><span>Worker Panel</span></div></div>
<nav aria-label="Panel sections">
<a href="#overview">__I_GRID__Overview</a>
<a href="#services">__I_SVC__Services</a>
<a href="#apisetup">__I_KEY__API Setup</a>
<a href="#mainconn">__I_LINK__Main Connection</a>
<a href="#tools">__I_TOOL__Tools</a>
<a href="#apidocs">__I_DOC__API Documentation</a>
<a href="#logs">__I_LOG__Logs</a>
<a href="#config">__I_CFG__Configuration</a>
</nav>
<div class="sidefoot">Stateless worker<br>Data lives on main server</div>
</aside>
<div class="wrap">
<header><div><h1>Worker Dashboard</h1><div class="sub" id="ver">Loading…</div></div>
<span class="pill" id="topStatus"><i></i>Checking…</span>
<form method="post" action="__BASE__/logout"><input type="hidden" name="csrf" value="__CSRF__">
<button class="ghost">Log out</button></form></header>
<main>
<div class="stats" id="overview">
<div class="stat"><div class="lab">CPU</div><div class="big" id="stCpu">—</div><div class="bar"><i id="stCpuBar" style="width:0%"></i></div><div class="det" id="stCpuDet">—</div></div>
<div class="stat"><div class="lab">Memory</div><div class="big" id="stRam">—</div><div class="bar"><i id="stRamBar" style="width:0%"></i></div><div class="det" id="stRamDet">—</div></div>
<div class="stat"><div class="lab">Disk</div><div class="big" id="stDisk">—</div><div class="bar"><i id="stDiskBar" style="width:0%"></i></div><div class="det" id="stDiskDet">—</div></div>
<div class="stat"><div class="lab">Uptime</div><div class="big" id="stUp">—</div><div class="det" id="stLoad">Load —</div></div>
<div class="stat"><div class="lab">Supplier API today</div><div class="big" id="stApi">—</div><div class="bar"><i id="stApiBar" style="width:0%"></i></div><div class="det" id="stApiDet">—</div></div>
</div>
<section class="card" id="services"><h2>Services</h2><p class="hint">Translation, API proxy, queue and panel processes.</p><div id="svc" class="mut">Loading…</div></section>
<section class="card"><h2>Supplier Proxy</h2><p class="hint">Budget, usage and credential status.</p><div id="sup" class="mut">Loading…</div></section>
<section class="card" id="apisetup"><h2>1688 / Supplier API Setup</h2>
<p class="hint">Credential is write-only and masked. Leave blank to keep the saved value.</p>
<label>Enable supplier API <select id="apiEnabled"><option value="1">Enabled</option><option value="0">Disabled</option></select></label>
<label>API userid / credential <input id="apiCred" type="password" placeholder="•••• configured — leave blank to keep" autocomplete="off"></label>
<label>Credential parameter <input id="apiParam" value="userid"></label>
<label>Allowed API hosts (comma separated) <input id="apiHosts" placeholder="api.example.com"></label>
<label>Daily budget (calls) <input id="apiBudget" type="number" min="0" max="100000"></label>
<label>Search overflow / day <input id="apiOverflow" type="number" min="0" max="10000"></label>
<div class="row"><button onclick="saveApi()">Save API setup</button>
<button class="ghost" onclick="testApi()">Test connection</button></div>
<pre id="apiOut" hidden></pre></section>
<section class="card" id="mainconn"><h2>Main Server Connection</h2>
<p class="hint">Main server connects by SSH tunnel / private link using the worker token. Get the token from main Admin → API Settings → Worker server → Show worker token.</p>
<label>Main website URL <input id="mainUrl" placeholder="https://your-shop.com"></label>
<label>Worker token (shared with main server) <input id="mainToken" type="password" placeholder="•••• configured — leave blank to keep" autocomplete="off"></label>
<label>Main server SSH host (for tunnel) <input id="mainSsh" placeholder="main-server-ip"></label>
<div class="row"><button onclick="saveMain()">Save connection</button>
<button class="ghost" onclick="testMain()">Test connection</button></div>
<pre id="mainOut" hidden></pre></section>
<section class="card" id="tools"><h2>Translation Test</h2>
<p class="hint">Batch of 10 recommended for product titles.</p>
<label>Language pair <select id="pair"><option value="zh-en">Chinese → English</option>
<option value="en-bn">English → Bangla</option><option value="en-zh">English → Chinese</option>
<option value="bn-en">Bangla → English</option></select></label>
<label>Text <textarea id="ttext" rows="3" maxlength="500" placeholder="Text to translate"></textarea></label>
<div class="row"><button onclick="testTranslate()">Translate</button></div><pre id="tout" hidden></pre></section>
<section class="card"><h2>External Link Extractor</h2>
<p class="hint">Paste another shop product link to extract its photo and title. Non-1688 links may use the browser capture fallback (Patchright by default; Camoucat/cloak optional) when enabled; the screenshot itself is not shown here (hasScreenshot only).</p>
<label>Product URL <input id="eurl" type="url" placeholder="https://shop.example/product/1"></label>
<div class="row"><button class="org" onclick="testExtract()">Extract photo / title</button></div><pre id="eout" hidden></pre>
<h2 style="margin-top:22px">Health &amp; Update</h2><div id="upd" class="mut">Loading…</div>
<div class="row"><button class="ghost" onclick="checkUpdate()">Check for update</button></div><pre id="updOut" hidden></pre></section>
<section class="card wide" id="apidocs"><h2>API Documentation</h2>
<p class="hint">Main server calls worker services with header <code>X-Worker-Token: &lt;worker token&gt;</code>.</p>
<div class="tablewrap"><table>
<tr><th>Service</th><th>Endpoint</th><th>Method / Body</th><th>Response</th></tr>
<tr><td>Translation health</td><td><code>http://127.0.0.1:5002/health</code></td><td>GET</td><td><code>{ok:true}</code></td></tr>
<tr><td>Translate batch</td><td><code>http://127.0.0.1:5002/translate</code></td><td>POST <code>{q:["玩具"],source:"zh",target:"en"}</code> · pairs zh-en, en-bn, en-zh, bn-en</td><td><code>{translatedText:["Toy"]}</code></td></tr>
<tr><td>Worker API health</td><td><code>http://127.0.0.1:8788/health</code></td><td>GET</td><td>usage today, calls by reason, blocked, overflow</td></tr>
<tr><td>External link extract</td><td><code>http://127.0.0.1:8788/extract-product</code></td><td>POST <code>{url:"https://shop.example/product/1"}</code></td><td><code>{ok,image,imageUrl,title,slugTitle,captureMethod?,browserEngine?,imageBase64?}</code> or errorCode; panel strips imageBase64, shows hasScreenshot</td></tr>
<tr><td>Supplier proxy</td><td><code>http://127.0.0.1:8788/proxy</code></td><td>POST supplier request + reason; credential added server-side</td><td>supplier JSON; 403 disabled, 429 budget</td></tr>
<tr><td>Panel health</td><td><code>http://&lt;worker-ip&gt;:8790/health</code></td><td>GET, no login</td><td><code>{ok,service:"panel",version}</code></td></tr>
</table></div>
<p class="hint" style="margin-top:12px">Errors: 401 wrong/missing token · 403 supplier disabled or host not allowed · 429 budget/rate limit · 502 service down. Worker is stateless — main server caches all results.</p>
<pre>curl -X POST http://127.0.0.1:5002/translate \
  -H "X-Worker-Token: &lt;token&gt;" -H "Content-Type: application/json" \
  -d '{"q":["儿童玩具"],"source":"zh","target":"en"}'</pre></section>
<section class="card wide" id="logs"><h2>Logs</h2><p class="hint">Bounded and redacted — secrets never shown.</p>
<div class="row"><label>Service <select id="lsvc"><option value="translate">Translation</option>
<option value="api">API / extractor / supplier</option><option value="queue">Queue timer</option>
<option value="panel">Panel</option></select></label>
<label>Lines <select id="llines"><option>50</option><option selected>100</option><option>200</option></select></label>
<button onclick="loadLogs()">Load logs</button></div><pre id="lout" hidden></pre></section>
<section class="card wide" id="config"><h2>Configuration</h2><p class="hint">Masked — secret values are never displayed.</p><div id="cfg" class="mut">Loading…</div></section>
</main></div></div><script>
const CSRF="__CSRF__";const BASE="__BASE__";
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=n=>n==null?"—":(n/1073741824).toFixed(2)+" GB";
const pct=p=>p==null?"—":p+"%";
async function api(path,body){const r=await fetch(BASE+path,body?{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":CSRF},body:JSON.stringify(body)}:{});return[r.status,await r.json().catch(()=>({}))]}
function show(id,obj){const e=document.getElementById(id);e.hidden=false;e.textContent=typeof obj==="string"?obj:JSON.stringify(obj,null,2)}
function setStat(id,barId,detId,val,p,det){document.getElementById(id).textContent=val;
if(barId)document.getElementById(barId).style.width=(p==null?0:Math.min(p,100))+"%";
if(detId)document.getElementById(detId).textContent=det}
async function load(){const[c,s]=await api("/api/status");if(c!==200){location.href=BASE+"/login";return}
document.getElementById("ver").textContent="Version "+s.version+" · stateless worker · auto-refresh 30s";
const y=s.system,u=s.supplier;
setStat("stCpu","stCpuBar","stCpuDet",pct(y.cpuPercent),y.cpuPercent,(y.cpuCount??"—")+" cores");
setStat("stRam","stRamBar","stRamDet",pct(y.memory.percent),y.memory.percent,fmt(y.memory.used)+" / "+fmt(y.memory.total));
setStat("stDisk","stDiskBar","stDiskDet",pct(y.disk.percent),y.disk.percent,fmt(y.disk.used)+" / "+fmt(y.disk.total));
document.getElementById("stUp").textContent=y.uptimeSeconds==null?"—":
Math.floor(y.uptimeSeconds/86400)+"d "+Math.floor(y.uptimeSeconds%86400/3600)+"h "+Math.floor(y.uptimeSeconds%3600/60)+"m";
document.getElementById("stLoad").textContent="Load "+(y.load.join(" / ")||"—");
const apiPct=u.dailyBudget&&u.usageToday!=null?Math.round(100*u.usageToday/u.dailyBudget):null;
setStat("stApi","stApiBar","stApiDet",(u.usageToday??"—")+"",apiPct,
"of "+(u.dailyBudget??"—")+" budget · blocked "+(u.blocked??"—")+" · overflow "+(u.overflowCalls??"—"));
const allActive=s.services.every(v=>v.state==="active");
const top=document.getElementById("topStatus");
top.className="pill"+(allActive&&u.apiReachable?"":" off");
top.innerHTML="<i></i>"+(allActive&&u.apiReachable?"All systems online":"Attention needed");
document.getElementById("svc").innerHTML="<table>"+s.services.map(v=>
`<tr><td><b>${esc(v.label)}</b><br><span class="mut">${esc(v.unit)}</span></td>
<td><span class="badge${v.state==="active"?"":" off"}"><i></i>${esc(v.state)}</span></td>
<td style="text-align:right"><button class="ghost" onclick="restartSvc('${v.key}')">Restart</button></td></tr>`).join("")+"</table>";
document.getElementById("sup").innerHTML=
`<table><tr><td>Status</td><td><span class="badge${u.enabled?"":" off"}"><i></i>${u.enabled?"enabled":"disabled"}</span></td></tr>
<tr><td>Hosts / credential</td><td>${u.hostsConfigured} host(s) · ${u.credentialConfigured?"•••• configured":"not set"}</td></tr>
<tr><td>Daily budget</td><td>${u.dailyBudget??esc(u.budgetNote)}</td></tr>
<tr><td>Usage today</td><td>${u.usageToday??"—"} calls · blocked ${u.blocked??"—"} · overflow ${u.overflowCalls??"—"}</td></tr>
<tr><td>Calls by reason</td><td>${esc(Object.entries(u.callsByReason??{}).map(([k,n])=>k+": "+n).join(" · ")||"—")}</td></tr></table>`;
if(!window.__prefilled){
document.getElementById("apiEnabled").value=u.enabled?"1":"0";
document.getElementById("apiParam").value=u.credentialParam||"userid";
document.getElementById("apiHosts").value=u.allowedHosts||"";
document.getElementById("apiBudget").value=u.dailyBudget??300;
document.getElementById("apiOverflow").value=u.overflowPerDay??100;}
if(!window.__prefilled){window.__prefilled=true;
document.getElementById("mainUrl").value=s.main?.url||"";
document.getElementById("mainSsh").value=s.main?.sshHost||"";}
document.getElementById("upd").innerHTML=`Version <b>${esc(s.version)}</b> · API ${u.apiReachable?'<span class="ok">reachable</span>':'<span class="bad">unreachable</span>'}`;
document.getElementById("cfg").innerHTML='<div class="tablewrap"><table>'+Object.entries(s.config).map(([k,v])=>
`<tr><td><code>${esc(k)}</code></td><td>${esc(v)}</td></tr>`).join("")+"</table></div>"}
async function restartSvc(k){if(!confirm("Restart "+k+"?"))return;const[c,r]=await api("/api/services/restart",{service:k});alert(r.ok?"Restarted "+k:(r.error||"Failed"));load()}
async function testTranslate(){const[a,b]=document.getElementById("pair").value.split("-");
const[c,r]=await api("/api/test/translate",{text:document.getElementById("ttext").value,source:a,target:b});show("tout",r)}
async function testExtract(){const[c,r]=await api("/api/test/extract",{url:document.getElementById("eurl").value});show("eout",r)}
async function loadLogs(){const s=document.getElementById("lsvc").value,n=document.getElementById("llines").value;
const r=await fetch(`${BASE}/api/logs?service=${s}&lines=${n}`);const j=await r.json();
show("lout",j.available?j.lines.join("\\n"):(j.message||j.error||"unavailable"))}
async function checkUpdate(){const[c,r]=await api("/api/update/check",{});show("updOut",r)}
async function saveApi(){const[c,r]=await api("/api/supplier/setup",{enabled:document.getElementById("apiEnabled").value,credential:document.getElementById("apiCred").value,credentialParam:document.getElementById("apiParam").value,allowedHosts:document.getElementById("apiHosts").value,dailyBudget:document.getElementById("apiBudget").value,overflow:document.getElementById("apiOverflow").value});show("apiOut",r);document.getElementById("apiCred").value="";load()}
async function testApi(){await saveApi();const[c,r]=await api("/api/supplier/test",{});show("apiOut",r)}
async function saveMain(){const[c,r]=await api("/api/main/setup",{mainUrl:document.getElementById("mainUrl").value,workerToken:document.getElementById("mainToken").value,mainSsh:document.getElementById("mainSsh").value});show("mainOut",r);document.getElementById("mainToken").value="";load()}
async function testMain(){await saveMain();const[c,r]=await api("/api/main/test",{mainUrl:document.getElementById("mainUrl").value});show("mainOut",r)}
document.addEventListener("input",e=>{if(e.target.matches("input,select,textarea"))window.__dirty=true});
load();setInterval(load,30000);
</script>"""

for _k, _v in NAVICON.items():
    DASH = DASH.replace("__I_" + _k.upper() + "__", _v)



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
                self.send_body(200, login_page(), "text/html")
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
                return self.send_body(429, login_page(
                    '<p class="bad">Too many attempts — wait 5 minutes.</p>'), "text/html")
            given = str(body.get("password", ""))
            given_email = str(body.get("email", "")).strip().lower()
            email_ok = (not panel_email()) or hmac.compare_digest(given_email, panel_email())
            if panel_secret() and email_ok and hmac.compare_digest(given, panel_secret()):
                _attempts.pop(ip, None)
                secure = "; Secure" if env("PANEL_COOKIE_SECURE") == "1" else ""
                cookie = (f"sw_session={make_session()}; Path={base_path() or '/'}; HttpOnly; "
                          f"SameSite=Strict; Max-Age={int(env('PANEL_SESSION_HOURS', '12')) * 3600}{secure}")
                return self.redirect(panel_url("/"), {"Set-Cookie": cookie})
            hits.append(now)
            _attempts[ip] = hits
            return self.send_body(401, login_page(
                '<p class="bad">Wrong email or password.</p>' if panel_email()
                else '<p class="bad">Wrong password.</p>'), "text/html")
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
            # Browser capture can take ~35s and returns a base64 screenshot
            # (up to ~2MB JSON); read it fully but never echo it to the panel.
            code, obj = http_json(base.rstrip("/") + "/extract-product", {"url": url},
                                  timeout=75, max_bytes=3_500_000)
            if code == 0:
                return self.send_body(502, {"ok": False, "error": "API service unavailable"})
            keep = {k: obj.get(k) for k in ("ok", "image", "imageUrl", "title",
                                            "slugTitle", "errorCode", "captureMethod",
                                            "browserEngine",
                                            "finalUrl", "host")
                    if obj.get(k) is not None}
            keep["hasScreenshot"] = bool(obj.get("imageBase64"))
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
            return self.send_body(200, test_main_connection(body))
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
