#!/usr/bin/env python3
"""Optional CloakBrowser capture fallback for non-1688 product links.

Boundary (important): this module only *captures* a product photo from
a rendered page and returns it to the main website. It never calls the
1688/supplier API and holds no supplier credential or budget logic --
the main site keeps doing its existing 1688 image search (with its own
cache/budget) using the returned ``imageUrl`` and/or ``imageBase64``
screenshot, uploading/hosting the screenshot first if its 1688 API
needs a URL.

Optional by design: ``cloakbrowser`` is imported lazily, only when a
capture is actually attempted, so the worker still runs stdlib-only
without it. A capture is attempted only when the operator has opted in
by installing the package AND setting CLOAKBROWSER_LICENSE_KEY (see
cloak_enabled); without a key we never launch, so the library can
never prompt for / sign up for a key from inside the service.

Safety: the initial URL and every subresource request go through the
same validation as the static extractor (http/https, no credentials,
ports 80/443, every DNS answer public). No login, no captcha solving,
no persistent profile/cookies: a fresh browser context per capture,
closed afterwards. Obvious captcha/login/block pages are reported as
"blocked" instead of being screenshotted for image search. The proxy
and license key are read from env and never logged or returned.
"""
import base64
import importlib
import importlib.util
import os
import re
import sys
import threading
import time
import urllib.parse
from types import SimpleNamespace

import extract_product as _ep

MAX_SCREENSHOT_BYTES = 1_500_000  # raw JPEG; base64 adds ~33%
_VIEWPORT = {"width": 1366, "height": 900}
_semaphore = threading.BoundedSemaphore(1)  # free tier: one session

_BLOCK_PHRASES = (
    "verify you are human", "verify that you are human",
    "are you a robot", "i'm not a robot", "im not a robot",
    "complete the captcha", "enter the captcha", "security check",
    "checking your browser", "access denied", "request blocked",
    "unusual traffic", "bot detection", "please enable javascript and cookies",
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


def _timeout_s():
    try:
        return max(5.0, min(90.0, float(os.environ.get("CLOAK_TIMEOUT_S") or 35)))
    except ValueError:
        return 35.0


def _load_cloak_module():
    """Import cloakbrowser or raise ImportError. Split out so tests can
    simulate a missing package without touching the real install."""
    return importlib.import_module("cloakbrowser")


def _cloak_importable():
    if "cloakbrowser" in sys.modules:
        return sys.modules["cloakbrowser"] is not None
    try:
        return importlib.util.find_spec("cloakbrowser") is not None
    except Exception:
        return False


def cloak_enabled():
    """ENABLE_CLOAK_FALLBACK=0 -> off. =1 -> operator explicitly on
    (capture still refuses to launch without package + license key).
    Unset -> auto-on only when the package is importable AND a license
    key is configured."""
    raw = (os.environ.get("ENABLE_CLOAK_FALLBACK") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return bool(os.environ.get("CLOAKBROWSER_LICENSE_KEY")) and _cloak_importable()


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


def _screenshot(page, img_index, deadline):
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
                            return data, "cloak-element"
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
            return data, "cloak-viewport"
    return None, ""


def capture_product(url, slug=""):
    """Render a non-1688 product page and capture its photo.

    Returns None when capture is unavailable/excluded (disabled, 1688
    host, package or license key missing) so the caller can keep the
    static result. Otherwise returns an extract_product-compatible
    dict; on success it carries imageUrl + image alias, and usually
    imageBase64 (JPEG screenshot) + imageContentType + captureMethod.
    Never raises, never logs the URL query, proxy, or license key."""
    url = str(url or "").strip()[:1000]
    host = ""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        pass
    if not host or is_1688_host(host) or not cloak_enabled():
        return None
    license_key = os.environ.get("CLOAKBROWSER_LICENSE_KEY") or ""
    if not license_key:
        return None  # never launch keyless: no signup prompt in-service
    try:
        cloak = _load_cloak_module()
    except Exception:
        return None

    base = {"ok": False, "title": "", "image": "", "imageUrl": "",
            "finalUrl": url, "host": host, "cached": False,
            "slugTitle": slug}
    deadline = time.time() + _timeout_s()
    try:
        _scheme, vhost, port, _path = _ep._validate_url(url)
        _ep._public_ips(vhost, port, deadline)
    except _ep.ExtractError as e:
        return {**base, "errorCode": e.code}

    if not _semaphore.acquire(timeout=3):
        return {**base, "errorCode": "rate-limited"}
    browser = context = None
    try:
        kwargs = {"headless": _env_flag("CLOAK_HEADLESS", True),
                  "humanize": _env_flag("CLOAK_HUMANIZE", True),
                  "license_key": license_key}
        proxy = os.environ.get("CLOAK_PROXY") or ""
        if proxy:
            kwargs["proxy"] = proxy  # never logged
            if _env_flag("CLOAK_GEOIP", False):
                kwargs["geoip"] = True
        browser = cloak.launch(**kwargs)
        if hasattr(browser, "new_context"):
            context = browser.new_context(viewport=_VIEWPORT)
            page = context.new_page()
        else:
            page = browser.new_page(viewport=_VIEWPORT)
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
        final_url = page.url or url
        final_host = (urllib.parse.urlsplit(final_url).hostname or "").lower()
        if is_1688_host(final_host):
            return None  # redirected to 1688: main handles those itself
        try:
            page.wait_for_load_state(
                "networkidle",
                timeout=max(500, min(8000, int((deadline - time.time()) * 1000))))
        except Exception:
            pass  # long-polling shops never go idle; DOM is enough
        try:
            page.evaluate(_SCROLL_JS)
            page.wait_for_timeout(600)
        except Exception:
            pass
        data = page.evaluate(_COLLECT_JS) or {}
        if _looks_blocked(data, final_url):
            return {**base, "errorCode": "blocked", "finalUrl": final_url,
                    "host": final_host, "captureMethod": "cloak-blocked"}
        meta = data.get("meta") or {}
        ld_name, _ld_image = _ep._jsonld_product(data.get("jsonld") or [])
        title = _ep._clean_title(
            meta.get("og:title") or ld_name or meta.get("twitter:title")
            or data.get("title") or data.get("h1"))
        if len(title) < 12:
            title = slug or title
        image_url, img_index, _ = _pick_image(
            data, title, final_url, deadline)
        shot, method = _screenshot(page, img_index, deadline)
        if not image_url and not shot:
            return {**base, "errorCode": "no-photo", "title": title,
                    "finalUrl": final_url, "host": final_host}
        result = {**base, "ok": True, "title": title or slug,
                  "image": image_url, "imageUrl": image_url,
                  "finalUrl": final_url, "host": final_host,
                  "captureMethod": method or "cloak-dom"}
        if shot:
            result["imageBase64"] = base64.b64encode(shot).decode("ascii")
            result["imageContentType"] = "image/jpeg"
        return result
    except Exception as e:
        code = "timeout" if ("timeout" in type(e).__name__.lower()
                             or "timeout" in str(e).lower()) else "blocked"
        return {**base, "errorCode": code}
    finally:
        for obj in (context, browser):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        _semaphore.release()
