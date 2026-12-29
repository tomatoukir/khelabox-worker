"""Optional browser capture fallback for non-1688 product links.

Boundary (important): this module only *captures* a product photo from
a rendered page and returns it to the main website. It never calls the
1688/supplier API and holds no supplier credential or budget logic --
the main site keeps doing its existing 1688 image search (with its own
cache/budget) using the returned ``imageBase64`` screenshot (preferred;
the 1688 API supports uploaded/base64 images) and/or ``imageUrl``.

Engines (BROWSER_ENGINE):
  - ``patchright`` (default): free, Apache-2.0 patched Playwright, no
    license key. It patches driver/CDP automation leaks but does NOT
    spoof fingerprints, so we deliberately inject no custom user-agent,
    headers, or fingerprint JS (Patchright best practice). Best results:
    headed under Xvfb (the installer wraps the API service), a
    persistent profile (PATCHRIGHT_PROFILE_DIR, replaceable, no login
    expected), and optionally real Chrome via PATCHRIGHT_CHANNEL=chrome
    (install.sh --with-chrome). Launch coherence uses only public
    Chromium/Playwright configuration: automation-flag suppression,
    --lang + TZ env for locale/timezone (no CDP emulation), WebRTC
    UDP leak prevention when a proxy is set, and passive human-like
    scroll/mouse movement (BROWSER_HUMANIZE, never clicks/captcha).
  - ``camoucat``: free Camoucat (renamed from Camoufox, Dec 2026;
    ``camoufox`` is accepted as an alias) patched Firefox with
    C++-level fingerprint spoofing (browser MPL-2.0, launcher MIT,
    still beta/pre-1.0, Firefox identities only). No license key,
    no proxy. Persistent profile (CAMOUCAT_PROFILE_DIR), host-coherent
    ``os="linux"`` fingerprint. If Camoucat is selected but its
    package/browser is unavailable, capture falls back to Patchright
    in the same request; a Camoucat ``blocked`` result does not chain
    another engine (time budget).
  - ``cloak``: optional CloakBrowser stealth Chromium. Only attempted
    when the package is installed AND CLOAKBROWSER_LICENSE_KEY is set;
    without a key we never launch, so the library can never prompt for
    / sign up for a key from inside the service.

All engines are imported lazily, only when a capture is actually
attempted, so the worker still runs stdlib-only without them. Missing
package/browser binary/disabled gracefully returns None and the caller
keeps the static result.

Safety: the initial URL and every subresource request go through the
same validation as the static extractor (http/https, no credentials,
ports 80/443, every DNS answer public). No login, no captcha solving.
Obvious captcha/login/block pages are reported as "blocked" instead
of being screenshotted for image search. One capture at a time. The
proxy and license key are read from env and never logged or returned.
"""
import base64
import importlib
import importlib.util
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from types import SimpleNamespace

import extract_product as _ep

MAX_SCREENSHOT_BYTES = 1_500_000  # raw JPEG; base64 adds ~33%
_VIEWPORT = {"width": 1366, "height": 900}
_semaphore = threading.BoundedSemaphore(1)  # one browser capture at a time


class _CaptureUnavailable(Exception):
    """Engine package/binary/profile unavailable: caller keeps static."""


_UNAVAILABLE = object()  # _capture_with_engine: engine unusable

_BLOCK_PHRASES = (
    "verify you are human", "verify that you are human",
    "are you a robot", "i'm not a robot", "im not a robot",
    "complete the captcha", "enter the captcha", "security check",
    "checking your browser", "access denied", "request blocked",
    "unusual traffic", "bot detection", "please enable javascript and cookies",
    "just a moment", "enable javascript and cookies to continue",
    "checking if the site connection is secure",
    "needs to review the security of your connection",
    "verify you are not a bot", "attention required!",
)
_LOGIN_PHRASES = (
    "sign in to continue", "log in to continue", "login to continue",
    "please sign in", "please log in", "you must be logged in",
)


def is_1688_host(host):
    host = (host or "").strip().rstrip(".").lower()
    return host == "1688.com" or host.endswith(".1688.com")


def _env_flag(name, default):
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _env_first(*names):
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip() != "":
            return value.strip()
    return ""


def browser_engine():
    """Selected engine: 'patchright' (default), 'camoucat' (alias
    'camoufox', the pre-rename name), or 'cloak'; '' if the operator
    set an unknown BROWSER_ENGINE (capture stays off)."""
    raw = (os.environ.get("BROWSER_ENGINE") or "patchright").strip().lower()
    if raw in ("patchright",):
        return "patchright"
    if raw in ("camoucat", "camoufox"):
        return "camoucat"
    if raw in ("cloak", "cloakbrowser"):
        return "cloak"
    return ""


def _headless():
    """BROWSER_HEADLESS (legacy CLOAK_HEADLESS) explicit wins. Default:
    headed when a DISPLAY exists (installer wraps the API service in
    xvfb-run, so headed is the VPS default -- Patchright best
    practice), headless otherwise so the service never breaks on a
    display-less box without Xvfb."""
    for name in ("BROWSER_HEADLESS", "CLOAK_HEADLESS"):
        raw = (os.environ.get(name) or "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
    return not os.environ.get("DISPLAY")


def browser_headless():
    """Effective headless mode for /health reporting."""
    return _headless()


def _timeout_s():
    try:
        return max(5.0, min(90.0, float(
            _env_first("BROWSER_TIMEOUT_S", "CLOAK_TIMEOUT_S") or 35)))
    except ValueError:
        return 35.0


def _proxy_url():
    return _env_first("BROWSER_PROXY", "CLOAK_PROXY")


def _proxy_dict(url):
    """Playwright proxy dict from a proxy URL (never logged)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme and parts.hostname:
            server = f"{parts.scheme}://{parts.hostname}"
            if parts.port:
                server += f":{parts.port}"
            proxy = {"server": server}
            if parts.username:
                proxy["username"] = urllib.parse.unquote(parts.username)
            if parts.password:
                proxy["password"] = urllib.parse.unquote(parts.password)
            return proxy
    except Exception:
        pass
    return {"server": url}


def _load_cloak_module():
    """Import cloakbrowser or raise ImportError. Split out so tests can
    simulate a missing package without touching the real install."""
    return importlib.import_module("cloakbrowser")


def _load_patchright_module():
    """Import patchright.sync_api or raise ImportError (test seam)."""
    return importlib.import_module("patchright.sync_api")


def _load_camoucat_module():
    """Import camoucat.sync_api or raise ImportError (test seam).
    Camoufox was renamed Camoucat in Dec 2026; the old camoufox PyPI
    package is only a redirect, so we import the new name."""
    return importlib.import_module("camoucat.sync_api")


def _importable(name):
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _enable_setting():
    """True/False if explicitly set, else None (auto).
    ENABLE_BROWSER_FALLBACK wins; ENABLE_CLOAK_FALLBACK is the legacy
    alias honored when the new name is unset."""
    for name in ("ENABLE_BROWSER_FALLBACK", "ENABLE_CLOAK_FALLBACK"):
        raw = (os.environ.get(name) or "").strip().lower()
        if raw in ("0", "false", "no", "off"):
            return False
        if raw in ("1", "true", "yes", "on"):
            return True
    return None


def browser_enabled():
    """Explicit 0 -> off. Explicit 1 -> operator on (capture still
    refuses gracefully if the engine is unusable: patchright package/
    binary missing, or cloak package/license key missing). Unset ->
    auto-on when the selected engine looks usable: patchright or
    camoucat package importable (no key needed), or cloak package +
    license key."""
    setting = _enable_setting()
    if setting is not None:
        return setting
    engine = browser_engine()
    if engine == "patchright":
        return _importable("patchright")
    if engine == "camoucat":
        return _importable("camoucat")
    if engine == "cloak":
        return bool(os.environ.get("CLOAKBROWSER_LICENSE_KEY")) \
            and _importable("cloakbrowser")
    return False


def cloak_enabled():
    """Back-compat: True only when cloak is the selected, enabled engine."""
    return browser_engine() == "cloak" and browser_enabled()


def patchright_enabled():
    return browser_engine() == "patchright" and browser_enabled()


def camoucat_enabled():
    return browser_engine() == "camoucat" and browser_enabled()


class _RouteGuard:
    """Playwright route handler: abort anything the static extractor
    would refuse to fetch. DNS results are cached per capture; note
    Chromium resolves again itself, so this is a guard rail on top of
    the validated initial URL, not IP pinning like the static path."""

    def __init__(self, deadline):
        self.deadline = deadline
        self._host_ok = {}

    def _allowed(self, url):
        try:
            parts = urllib.parse.urlsplit(url)
        except Exception:
            return False
        scheme = parts.scheme.lower()
        if scheme in ("data", "blob", "about"):
            return True  # inline subresources, no network fetch
        if scheme not in ("http", "https"):
            return False
        try:
            _scheme, host, port, _path = _ep._validate_url(url)
        except _ep.ExtractError:
            return False
        key = (host, port)
        if key not in self._host_ok:
            try:
                _ep._public_ips(host, port, self.deadline)
                self._host_ok[key] = True
            except Exception:
                self._host_ok[key] = False
        return self._host_ok[key]

    def __call__(self, route, request=None):
        url = ""
        try:
            url = (request or route.request).url
        except Exception:
            pass
        try:
            if url and self._allowed(url):
                route.continue_()
            else:
                route.abort()
        except Exception:
            pass  # page may already be closing; never raise into Playwright


_COLLECT_JS = """/*shopworker-collect*/ () => {
  const meta = {};
  document.querySelectorAll('meta[property],meta[name]').forEach(m => {
    const k = (m.getAttribute('property') || m.getAttribute('name') || '').toLowerCase();
    const v = m.getAttribute('content');
    if (k && v && !(k in meta)) meta[k] = v.trim();
  });
  const imgs = Array.from(document.images).slice(0, 80).map((img, i) => {
    const r = img.getBoundingClientRect();
    return {index: i, src: img.currentSrc || img.src || '',
      srcset: img.srcset || '', alt: img.alt || '',
      width: img.naturalWidth || 0, height: img.naturalHeight || 0,
      clientWidth: Math.round(r.width), clientHeight: Math.round(r.height),
      visible: r.width > 0 && r.height > 0};
  });
  const jsonld = Array.from(
    document.querySelectorAll('script[type="application/ld+json"]'))
    .slice(0, 10).map(s => (s.textContent || '').slice(0, 200000));
  const captcha = !!document.querySelector(
    '.g-recaptcha,.h-captcha,.cf-turnstile,iframe[src*="recaptcha"],' +
    'iframe[src*="hcaptcha"],iframe[src*="challenges.cloudflare.com"]');
  return {
    title: document.title || '',
    h1: (document.querySelector('h1') || {}).textContent || '',
    meta: meta, imgs: imgs, jsonld: jsonld,
    imageSrc: ((document.querySelector('link[rel="image_src"]') || {}).href || ''),
    bodyText: (document.body ? document.body.innerText : '').slice(0, 4000),
    hasPassword: !!document.querySelector('input[type="password"]'),
    captcha: captcha,
  };
}"""

_SCROLL_JS = """/*shopworker-scroll*/ () => {
  window.scrollTo(0, Math.min(document.body ? document.body.scrollHeight : 0, 2400));
}"""


def _looks_blocked(data, final_url):
    title = (data.get("title") or "").lower()
    body = (data.get("bodyText") or "").lower()
    path = urllib.parse.urlsplit(final_url).path.lower()
    if any(p in title or p in body for p in _BLOCK_PHRASES):
        return True
    if data.get("captcha") and ("captcha" in body or "verify" in body
                                or "robot" in body or "human" in body):
        return True
    if data.get("hasPassword") and (
            any(p in title or p in body for p in _LOGIN_PHRASES)
            or re.search(r"/(login|sign-?in|account/login)(/|$)", path)):
        return True
    return False


def _pick_image(data, title, final_url, deadline):
    """(image_url, img_index) using the static extractor's scoring."""
    ld_name, ld_image = _ep._jsonld_product(data.get("jsonld") or [])
    imgs = []
    for img in data.get("imgs") or []:
        w, h = int(img.get("width") or 0), int(img.get("height") or 0)
        cw, ch = int(img.get("clientWidth") or 0), int(img.get("clientHeight") or 0)
        if (0 < w < 120 and 0 < h < 120) or (0 < cw < 60 and 0 < ch < 60):
            continue  # icons/thumbs: never the product photo
        imgs.append({"src": img.get("src") or "", "srcset": img.get("srcset") or "",
                     "alt": img.get("alt") or "",
                     "width": str(w or cw or ""), "height": str(h or ch or ""),
                     "_index": img.get("index")})
    parser = SimpleNamespace(meta=data.get("meta") or {},
                             image_src=data.get("imageSrc") or "", imgs=imgs)
    index_by_url = {}
    for img in imgs:
        for cand in (img["src"], _ep._srcset_best(img["srcset"])[0]):
            if cand:
                index_by_url.setdefault(
                    urllib.parse.urljoin(final_url, cand), img["_index"])
    for _score, cand in _ep._image_candidates(parser, ld_image, title):
        url = _ep._valid_image_url(cand, final_url, deadline)
        if url:
            return url, index_by_url.get(url), ld_name
    return "", None, ld_name


def _screenshot(page, img_index, deadline, prefix="patchright"):
    """(jpeg_bytes, capture_method). Element shot of the product image
    when possible, else the viewport. Oversized shots are retried at
    lower quality, then dropped (imageUrl may still be usable)."""
    def capped(data):
        return data if data and len(data) <= MAX_SCREENSHOT_BYTES else None

    if img_index is not None and time.time() < deadline:
        try:
            elements = page.query_selector_all("img")
            if 0 <= img_index < len(elements):
                el = elements[img_index]
                try:
                    el.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass
                box = None
                try:
                    box = el.bounding_box()
                except Exception:
                    pass
                if not box or (box.get("width", 0) >= 100
                               and box.get("height", 0) >= 100):
                    for quality in (82, 60):
                        data = capped(el.screenshot(type="jpeg", quality=quality))
                        if data:
                            return data, f"{prefix}-element"
        except Exception:
            pass  # fall through to viewport
    if time.time() >= deadline:
        return None, ""
    for quality in (78, 55):
        try:
            data = capped(page.screenshot(type="jpeg", quality=quality,
                                          full_page=False))
        except Exception:
            return None, ""
        if data:
            return data, f"{prefix}-viewport"
    return None, ""


_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_TIMEZONE_RE = re.compile(r"^[A-Za-z_+-]+(/[A-Za-z_+-]+)*$")


def _browser_locale():
    locale = _env_first("BROWSER_LOCALE")
    return locale if _LOCALE_RE.match(locale or "") else ""


def _browser_timezone():
    timezone = _env_first("BROWSER_TIMEZONE")
    return timezone if _TIMEZONE_RE.match(timezone or "") else ""


def _context_kwargs(headless, engine="patchright"):
    kwargs = {}
    if headless:
        kwargs["viewport"] = _VIEWPORT
    else:
        kwargs["no_viewport"] = True  # headed: real window size
    if engine != "patchright":
        # Cloak wrapper path keeps context locale/timezone; the
        # Patchright path deliberately avoids CDP emulation for these
        # (see _open_patchright_page: --lang arg + TZ process env,
        # which Chromium/ICU read natively at startup).
        locale = _browser_locale()
        if locale:
            kwargs["locale"] = locale
        timezone = _browser_timezone()
        if timezone:
            kwargs["timezone_id"] = timezone
    return kwargs


def _humanize_enabled(engine):
    if engine == "cloak":
        return _env_flag("CLOAK_HUMANIZE",
                         _env_flag("BROWSER_HUMANIZE", True))
    return _env_flag("BROWSER_HUMANIZE", True)


def _open_patchright_page():
    """(closables, context, page). Raises _CaptureUnavailable when the
    package, browser binary, channel, or profile dir is unusable."""
    try:
        sync_api = _load_patchright_module()
    except Exception:
        raise _CaptureUnavailable("patchright package missing")
    headless = _headless()
    profile_dir = (_env_first("PATCHRIGHT_PROFILE_DIR")
                   or "/opt/shop-worker/browser-profile")
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except Exception:
        raise _CaptureUnavailable("profile dir not writable")
    kwargs = {"headless": headless, **_context_kwargs(headless)}
    # Public Playwright launch option: drop automation/software-GL
    # default flags that are well-known bot tells. Patchright already
    # removes --enable-automation; listing it is harmless if absent.
    kwargs["ignore_default_args"] = ["--enable-automation",
                                     "--enable-unsafe-swiftshader"]
    args = []
    locale = _browser_locale()
    if locale:
        # Native Chromium locale (UI language + Accept-Language +
        # navigator.language) instead of CDP locale emulation.
        args.append(f"--lang={locale}")
    channel = _env_first("PATCHRIGHT_CHANNEL")
    if channel:
        kwargs["channel"] = channel  # e.g. "chrome" = real Chrome
    proxy = _proxy_url()
    if proxy:
        kwargs["proxy"] = _proxy_dict(proxy)  # creds out of argv, never logged
        # Standard Chromium flag: keep WebRTC UDP inside the proxy so
        # ICE candidates cannot leak the VPS address around it.
        args.append("--force-webrtc-ip-handling-policy="
                    "disable_non_proxied_udp")
    if _env_flag("BROWSER_NO_SANDBOX", False):
        # Opt-in only (e.g. root in Docker); sandbox-off is a bot tell.
        args.append("--no-sandbox")
    if args:
        kwargs["args"] = args
    timezone = _browser_timezone()
    if timezone:
        # ICU/Chromium read TZ at process start: coherent timezone
        # without CDP timezone emulation. Preserve the service env
        # (HOME/DISPLAY/paths) and override only TZ.
        kwargs["env"] = {**os.environ, "TZ": timezone}
    # No custom user-agent/headers/fingerprint JS: Patchright best
    # practice is to leave the real browser identity untouched.
    pw = None
    try:
        pw = sync_api.sync_playwright().start()
        context = pw.chromium.launch_persistent_context(profile_dir, **kwargs)
    except Exception as e:
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass
        msg = str(e).lower()
        if any(t in msg for t in ("executable doesn't exist",
                                  "executable does not exist",
                                  "patchright install", "playwright install",
                                  "no such file", "channel",
                                  "not found", "missing")):
            raise _CaptureUnavailable("patchright browser unavailable")
        raise
    page = context.pages[0] if getattr(context, "pages", None) \
        else context.new_page()
    return [context, pw], context, page


def _open_cloak_page(license_key):
    """(closables, context, page) for the optional CloakBrowser engine."""
    try:
        cloak = _load_cloak_module()
    except Exception:
        raise _CaptureUnavailable("cloakbrowser package missing")
    headless = _headless()
    kwargs = {"headless": headless,
              "humanize": _humanize_enabled("cloak"),
              "license_key": license_key}
    proxy = _proxy_url()
    if proxy:
        kwargs["proxy"] = proxy  # never logged
        if _env_flag("CLOAK_GEOIP", False):
            kwargs["geoip"] = True
    browser = cloak.launch(**kwargs)
    context = None
    if hasattr(browser, "new_context"):
        context = browser.new_context(**_context_kwargs(headless, "cloak"))
        page = context.new_page()
    else:
        page = browser.new_page(viewport=_VIEWPORT)
    return [context, browser], context, page


class _ContextManagerClosable:
    """Adapter so a context manager (Camoucat) fits the closables
    list: close() runs __exit__ exactly once."""

    def __init__(self, manager):
        self._manager = manager
        self._closed = False

    def close(self):
        if not self._closed:
            self._closed = True
            self._manager.__exit__(None, None, None)


def _open_camoucat_page():
    """(closables, context, page) for the free Camoucat engine
    (patched Firefox, renamed from Camoufox). Raises
    _CaptureUnavailable when the package, fetched browser build, or
    profile dir is unusable; the caller then falls back to
    Patchright. No proxy by default; BROWSER_PROXY stays an optional
    env passed as a Playwright proxy dict (creds out of argv)."""
    try:
        sync_api = _load_camoucat_module()
    except Exception:
        raise _CaptureUnavailable("camoucat package missing")
    profile_dir = (_env_first("CAMOUCAT_PROFILE_DIR")
                   or "/opt/shop-worker/camoucat-profile")
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except Exception:
        raise _CaptureUnavailable("profile dir not writable")
    base_kwargs = {
        "persistent_context": True,
        "user_data_dir": profile_dir,
        "headless": _headless(),
        # Host-coherent fingerprint OS: the VPS is Linux, so present
        # a Linux Firefox identity rather than a Windows/macOS one
        # whose fonts/GPU would mismatch the host.
        "os": "linux",
    }
    optional_kwargs = {}
    if _humanize_enabled("camoucat"):
        optional_kwargs["humanize"] = True
    locale = _browser_locale()
    if locale:
        # Opt-in only: a locale that mismatches the egress IP's
        # apparent location is itself a tell (no proxy by default).
        optional_kwargs["locale"] = locale
    proxy = _proxy_url()
    if proxy:
        base_kwargs["proxy"] = _proxy_dict(proxy)  # never logged

    def _enter(kwargs):
        manager = sync_api.Camoucat(**kwargs)
        context = manager.__enter__()
        return manager, context

    try:
        try:
            manager, context = _enter({**base_kwargs, **optional_kwargs})
        except TypeError:
            if not optional_kwargs:
                raise
            # Older/newer launcher without humanize/locale kwargs:
            # retry once with only the core options.
            manager, context = _enter(base_kwargs)
    except Exception as e:
        msg = str(e).lower()
        if any(t in msg for t in ("executable doesn't exist",
                                  "executable does not exist",
                                  "camoucat fetch", "camoufox fetch",
                                  "no such file", "not found",
                                  "missing", "not installed",
                                  "download")):
            raise _CaptureUnavailable("camoucat browser unavailable")
        raise
    page = context.pages[0] if getattr(context, "pages", None) \
        else context.new_page()
    return [_ContextManagerClosable(manager)], context, page


def _challenge_pending(page):
    try:
        title = (page.title() or "").lower()
    except Exception:
        title = ""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    return "just a moment" in title or "__cf_chl" in url


def _wait_for_challenge(page, deadline):
    """Cloudflare-style interstitials often clear on their own in a
    real headed browser after a few seconds. Poll (bounded, leaving
    time to collect/screenshot) instead of screenshotting the
    challenge page. Never clicks/solves anything. Returns True if
    the interstitial is still pending."""
    end = min(deadline - 6, time.time() + 20)
    for _ in range(20):
        if not _challenge_pending(page) or time.time() >= end:
            break
        try:
            page.wait_for_timeout(1000)
        except Exception:
            break
    return _challenge_pending(page)


def _human_passive(page, deadline):
    """Our own passive human-like behavior before collect/screenshot:
    a curved mouse path and gradual wheel-scroll bursts with small
    randomized delays. Never clicks, types, or touches any captcha/
    challenge element. Bounded by the deadline; failures ignored."""
    rng = random.Random()
    try:
        if time.time() + 4 >= deadline:
            return
        # Quadratic Bezier mouse path across the viewport.
        x0, y0 = rng.uniform(120, 320), rng.uniform(120, 260)
        cx, cy = rng.uniform(420, 620), rng.uniform(140, 320)
        x1, y1 = rng.uniform(640, 920), rng.uniform(380, 560)
        steps = 14
        for i in range(1, steps + 1):
            if time.time() + 3 >= deadline:
                return
            t = i / steps
            # Ease in/out so speed varies like a hand, not a robot.
            e = t * t * (3 - 2 * t)
            x = (1 - e) ** 2 * x0 + 2 * (1 - e) * e * cx + e ** 2 * x1
            y = (1 - e) ** 2 * y0 + 2 * (1 - e) * e * cy + e ** 2 * y1
            page.mouse.move(x, y)
            page.wait_for_timeout(rng.randint(25, 80))
        # Gradual scroll down in wheel bursts, then settle partway
        # back up so lazy-loaded product images trigger.
        for _ in range(rng.randint(4, 6)):
            if time.time() + 3 >= deadline:
                return
            page.mouse.wheel(0, rng.randint(240, 520))
            page.wait_for_timeout(rng.randint(140, 380))
        page.mouse.wheel(0, -rng.randint(200, 420))
        page.wait_for_timeout(rng.randint(250, 550))
    except Exception:
        pass


def _clean_final_url(url):
    """Drop Cloudflare challenge tokens from the returned URL."""
    try:
        parts = urllib.parse.urlsplit(url)
        qs = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
              if not k.startswith("__cf_chl")]
        return urllib.parse.urlunsplit(
            parts._replace(query=urllib.parse.urlencode(qs)))
    except Exception:
        return url


def _capture_with_engine(engine, url, host, slug, deadline, license_key):
    """One capture attempt with a single engine. Returns a result
    dict, _UNAVAILABLE when the engine package/browser is unusable,
    or None when the page redirected to 1688. The caller holds the
    one-capture semaphore."""
    base = {"ok": False, "title": "", "image": "", "imageUrl": "",
            "finalUrl": url, "host": host, "cached": False,
            "slugTitle": slug, "browserEngine": engine}
    closables = []
    try:
        try:
            if engine == "patchright":
                closables, context, page = _open_patchright_page()
            elif engine == "camoucat":
                closables, context, page = _open_camoucat_page()
            else:
                closables, context, page = _open_cloak_page(license_key)
        except _CaptureUnavailable as e:
            # Safe to log: our own reason strings, no URL/proxy/key.
            print(f"[browser-capture] unavailable engine={engine}: {e}",
                  flush=True)
            return _UNAVAILABLE
        guard = _RouteGuard(deadline)
        try:
            (context or page).route("**/*", guard)
        except Exception:
            page.route("**/*", guard)
        remaining_ms = max(1000, int((deadline - time.time()) * 1000))
        try:
            page.set_default_timeout(remaining_ms)
        except Exception:
            pass
        page.goto(url, wait_until="domcontentloaded", timeout=remaining_ms)
        if _wait_for_challenge(page, deadline) \
                and time.time() + 10 < deadline:
            # One reload: a clearance cookie set during the first
            # interstitial sometimes passes on the second load.
            try:
                page.reload(
                    wait_until="domcontentloaded",
                    timeout=max(1000, int((deadline - time.time()) * 1000)))
                _wait_for_challenge(page, deadline)
            except Exception:
                pass
        final_url = _clean_final_url(page.url or url)
        final_host = (urllib.parse.urlsplit(final_url).hostname or "").lower()
        if is_1688_host(final_host):
            return None  # redirected to 1688: main handles those itself
        try:
            page.wait_for_load_state(
                "networkidle",
                timeout=max(500, min(8000, int((deadline - time.time()) * 1000))))
        except Exception:
            pass  # long-polling shops never go idle; DOM is enough
        if engine in ("patchright", "camoucat") \
                and _humanize_enabled(engine):
            _human_passive(page, deadline)
        else:
            try:
                page.evaluate(_SCROLL_JS)
                page.wait_for_timeout(600)
            except Exception:
                pass
        data = page.evaluate(_COLLECT_JS) or {}
        if _looks_blocked(data, final_url):
            return {**base, "errorCode": "blocked", "finalUrl": final_url,
                    "host": final_host, "captureMethod": f"{engine}-blocked"}
        meta = data.get("meta") or {}
        ld_name, _ld_image = _ep._jsonld_product(data.get("jsonld") or [])
        title = _ep._clean_title(
            meta.get("og:title") or ld_name or meta.get("twitter:title")
            or data.get("title") or data.get("h1"))
        if len(title) < 12:
            title = slug or title
        image_url, img_index, _ = _pick_image(
            data, title, final_url, deadline)
        shot, method = _screenshot(page, img_index, deadline, prefix=engine)
        if not image_url and not shot:
            return {**base, "errorCode": "no-photo", "title": title,
                    "finalUrl": final_url, "host": final_host}
        result = {**base, "ok": True, "title": title or slug,
                  "image": image_url, "imageUrl": image_url,
                  "finalUrl": final_url, "host": final_host,
                  "captureMethod": method or f"{engine}-dom"}
        if shot:
            result["imageBase64"] = base64.b64encode(shot).decode("ascii")
            result["imageContentType"] = "image/jpeg"
        return result
    except Exception as e:
        # Type only: messages can embed proxy/URL details.
        print(f"[browser-capture] failed engine={engine}: "
              f"{type(e).__name__}", flush=True)
        code = "timeout" if ("timeout" in type(e).__name__.lower()
                             or "timeout" in str(e).lower()) else "blocked"
        return {**base, "errorCode": code}
    finally:
        for obj in closables:
            try:
                if obj is not None:
                    if hasattr(obj, "stop") and not hasattr(obj, "close"):
                        obj.stop()
                    else:
                        obj.close()
            except Exception:
                pass


def capture_product(url, slug=""):
    """Render a non-1688 product page and capture its photo.

    Returns None when capture is unavailable/excluded (disabled, 1688
    host, engine package/binary missing, cloak license key missing)
    so the caller can keep the static result. Otherwise returns an
    extract_product-compatible dict with browserEngine; on success it
    carries imageUrl + image alias, and usually imageBase64 (JPEG
    screenshot) + imageContentType + captureMethod. When Camoucat is
    selected but unavailable, Patchright is tried in the same
    request (same deadline); a Camoucat blocked result does not
    chain another engine. Never raises, never logs the URL query,
    proxy, or license key."""
    url = str(url or "").strip()[:1000]
    host = ""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        pass
    engine = browser_engine()
    if not host or is_1688_host(host) or not engine or not browser_enabled():
        return None
    license_key = os.environ.get("CLOAKBROWSER_LICENSE_KEY") or ""
    if engine == "cloak" and not license_key:
        return None  # never launch keyless: no signup prompt in-service

    base = {"ok": False, "title": "", "image": "", "imageUrl": "",
            "finalUrl": url, "host": host, "cached": False,
            "slugTitle": slug, "browserEngine": engine}
    deadline = time.time() + _timeout_s()
    try:
        _scheme, vhost, port, _path = _ep._validate_url(url)
        _ep._public_ips(vhost, port, deadline)
    except _ep.ExtractError as e:
        return {**base, "errorCode": e.code}

    if not _semaphore.acquire(timeout=3):
        return {**base, "errorCode": "rate-limited"}
    try:
        result = _capture_with_engine(engine, url, host, slug,
                                      deadline, license_key)
        if result is _UNAVAILABLE and engine == "camoucat" \
                and time.time() + 5 < deadline:
            # Camoucat package/browser unavailable: fall back to the
            # free default engine instead of giving up. A blocked
            # Camoucat result is a dict, so it never reaches here,
            # and a 1688 redirect (None) does not chain either.
            print("[browser-capture] camoucat unavailable; "
                  "falling back to patchright", flush=True)
            result = _capture_with_engine("patchright", url, host, slug,
                                          deadline, license_key)
        return None if result is _UNAVAILABLE else result
    finally:
        _semaphore.release()
