#!/usr/bin/env python3
"""Browser capture fallback tests with fake patchright/cloakbrowser.

No network, no real browser/binary download, no license signup: fake
modules are injected into sys.modules and DNS/static fetch are stubbed.
Covers: Patchright is the free default engine and works with NO license
key, CloakBrowser remains optional and still requires a key, 1688 host
excluded, fallback only on blocked/no-photo/timeout (or explicit
force), screenshot base64 returned, route guard blocks
private-IP/credential/non-http requests, captcha page -> blocked,
missing package/browser binary gracefully returns the static error,
legacy ENABLE_CLOAK_FALLBACK alias honored.
Run: python3 tests/test_browser_capture.py"""
import base64
import ipaddress
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

# Isolate from any real browser/cloak config in the developer's shell.
for k in ("BROWSER_ENGINE", "ENABLE_BROWSER_FALLBACK", "BROWSER_HEADLESS",
          "BROWSER_TIMEOUT_S", "BROWSER_PROXY", "BROWSER_LOCALE",
          "BROWSER_TIMEZONE", "BROWSER_NO_SANDBOX", "PATCHRIGHT_CHANNEL",
          "ENABLE_CLOAK_FALLBACK", "CLOAK_PROXY", "CLOAK_HEADLESS",
          "CLOAK_HUMANIZE", "CLOAK_TIMEOUT_S", "CLOAK_GEOIP",
          "CLOAKBROWSER_LICENSE_KEY", "DISPLAY"):
    os.environ.pop(k, None)
os.environ["PATCHRIGHT_PROFILE_DIR"] = tempfile.mkdtemp(prefix="sw-profile-")

import extract_product as ep  # noqa: E402
import browser_capture as bc  # noqa: E402

ELEMENT_JPEG = b"\xff\xd8\xff\xe0fake-element-jpeg"
VIEWPORT_JPEG = b"\xff\xd8\xff\xe0fake-viewport-jpeg"
PATCHRIGHT_LAUNCHES = []
CLOAK_LAUNCHES = []
PAGE_DATA = {}
PATCHRIGHT_ERROR = [None]  # exception to raise on launch, if set


class FakeElement:
    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def bounding_box(self):
        return {"x": 0, "y": 0, "width": 600, "height": 600}

    def screenshot(self, type="jpeg", quality=80):
        assert type == "jpeg"
        return ELEMENT_JPEG


class FakeRoute:
    def __init__(self, url):
        self.request = types.SimpleNamespace(url=url)
        self.action = None

    def continue_(self):
        self.action = "continue"

    def abort(self):
        self.action = "abort"


class FakePage:
    def __init__(self):
        self.url = "about:blank"
        self.guard = None

    def route(self, pattern, handler):
        self.guard = handler

    def set_default_timeout(self, ms):
        pass

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def wait_for_load_state(self, state, timeout=None):
        pass

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, script):
        if "shopworker-collect" in script:
            return PAGE_DATA
        return None

    def query_selector_all(self, selector):
        assert selector == "img"
        return [FakeElement()]

    def screenshot(self, type="jpeg", quality=80, full_page=False):
        return VIEWPORT_JPEG


class FakeContext:
    def __init__(self):
        self.page = FakePage()
        self.pages = [self.page]
        self.guard = None
        self.closed = False

    def route(self, pattern, handler):
        self.guard = handler

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


LAST_CONTEXT = {}


def _new_context():
    ctx = FakeContext()
    LAST_CONTEXT["ctx"] = ctx
    return ctx


# --- fake Patchright (sync_api.sync_playwright) ---
class FakeChromium:
    def launch_persistent_context(self, user_data_dir, **kwargs):
        PATCHRIGHT_LAUNCHES.append((user_data_dir, kwargs))
        if PATCHRIGHT_ERROR[0] is not None:
            raise PATCHRIGHT_ERROR[0]
        return _new_context()


class FakePlaywright:
    def __init__(self):
        self.chromium = FakeChromium()
        self.stopped = False

    def stop(self):
        self.stopped = True


class FakeSyncPlaywrightCM:
    def start(self):
        return FakePlaywright()


fake_patchright_sync = types.ModuleType("patchright.sync_api")
fake_patchright_sync.sync_playwright = lambda: FakeSyncPlaywrightCM()
fake_patchright = types.ModuleType("patchright")
fake_patchright.sync_api = fake_patchright_sync
sys.modules["patchright"] = fake_patchright
sys.modules["patchright.sync_api"] = fake_patchright_sync

# --- fake CloakBrowser ---
class FakeCloakBrowser:
    def new_context(self, viewport=None, **kwargs):
        return _new_context()

    def close(self):
        pass


def fake_cloak_launch(**kwargs):
    CLOAK_LAUNCHES.append(kwargs)
    return FakeCloakBrowser()


fake_cloak = types.ModuleType("cloakbrowser")
fake_cloak.launch = fake_cloak_launch
sys.modules["cloakbrowser"] = fake_cloak

# --- stub DNS: everything public except private.example ---
def fake_public_ips(host, port, deadline):
    if host in ("private.example", "127.0.0.1", "localhost"):
        raise ep.ExtractError("invalid")
    return [ipaddress.ip_address("93.184.216.34")]


ep._public_ips = fake_public_ips

PRODUCT_DATA = {
    "title": "Remote Control Car for Kids - ToyShop",
    "h1": "Remote Control Car for Kids",
    "meta": {"og:title": "Remote Control Car for Kids",
             "og:image": "https://img.shop.example/product/car.jpg"},
    "imgs": [{"index": 0, "src": "https://img.shop.example/product/car.jpg",
              "srcset": "", "alt": "remote control car",
              "width": 800, "height": 800,
              "clientWidth": 600, "clientHeight": 600, "visible": True}],
    "jsonld": [], "imageSrc": "",
    "bodyText": "Remote control car, add to cart",
    "hasPassword": False, "captcha": False,
}
PAGE_DATA = PRODUCT_DATA


def static_blocked(url, deadline):
    raise ep.ExtractError("blocked")


def static_ok(url, deadline):
    html = (b'<html><head><title>Static Product Title Here</title>'
            b'<meta property="og:image" content="https://img.shop.example/s.jpg">'
            b'</head><body></body></html>')
    return url, "text/html; charset=utf-8", html


def reset(static):
    PATCHRIGHT_LAUNCHES.clear()
    CLOAK_LAUNCHES.clear()
    PATCHRIGHT_ERROR[0] = None
    ep._rate_hits.clear()
    ep._fetch_page = static


# 1) Default engine is Patchright and works with NO license key.
assert "CLOAKBROWSER_LICENSE_KEY" not in os.environ
assert bc.browser_engine() == "patchright" and bc.browser_enabled()
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is True, r
assert r["browserEngine"] == "patchright", r
assert r["captureMethod"] == "patchright-element", r
assert r["imageUrl"] == "https://img.shop.example/product/car.jpg", r
assert r["image"] == r["imageUrl"], r
assert base64.b64decode(r["imageBase64"]) == ELEMENT_JPEG, r
assert r["imageContentType"] == "image/jpeg"
assert r["title"] == "Remote Control Car for Kids", r
assert len(PATCHRIGHT_LAUNCHES) == 1 and not CLOAK_LAUNCHES
profile_dir, kwargs = PATCHRIGHT_LAUNCHES[0]
assert profile_dir == os.environ["PATCHRIGHT_PROFILE_DIR"], profile_dir
assert kwargs["headless"] is True  # no DISPLAY in test env
assert kwargs["viewport"] == {"width": 1366, "height": 900}
# No fingerprint/UA injection, no channel/proxy by default.
for banned in ("user_agent", "extra_http_headers", "channel", "proxy",
               "license_key", "humanize"):
    assert banned not in kwargs, kwargs
print("patchright default, no key, screenshot base64 OK")

# 2) 1688 host excluded even when static is blocked / forced.
reset(static_blocked)
r = ep.extract_product("https://detail.1688.com/offer/123.html")
assert r["ok"] is False and r["errorCode"] == "blocked", r
assert not PATCHRIGHT_LAUNCHES and not CLOAK_LAUNCHES
r = ep.extract_product("https://www.1688.com/item/1", browser_fallback=True)
assert r["errorCode"] == "blocked" and not PATCHRIGHT_LAUNCHES, r
assert bc.capture_product("https://detail.1688.com/offer/1.html") is None
assert bc.is_1688_host("detail.1688.com") and bc.is_1688_host("1688.com")
assert not bc.is_1688_host("not1688.com")
assert not bc.is_1688_host("1688.com.evil.example")
print("1688 excluded OK")

# 3) Fallback only on blocked/no-photo/timeout; force overrides success.
reset(static_ok)
r = ep.extract_product("https://shop.example/product/static-thing-1")
assert r["ok"] is True and r["image"] == r["imageUrl"], r
assert not PATCHRIGHT_LAUNCHES and "imageBase64" not in r, r
r = ep.extract_product("https://shop.example/product/static-thing-1",
                       browser_fallback=False)
assert r["ok"] is True and not PATCHRIGHT_LAUNCHES, r
r = ep.extract_product("https://shop.example/product/static-thing-1",
                       browser_fallback=True)
assert r["ok"] is True and r.get("imageBase64"), r
assert len(PATCHRIGHT_LAUNCHES) == 1


def static_invalid(url, deadline):
    raise ep.ExtractError("invalid")


reset(static_invalid)
r = ep.extract_product("https://shop.example/product/x-1", browser_fallback=True)
assert r["errorCode"] == "invalid" and not PATCHRIGHT_LAUNCHES, r
print("fallback trigger rules OK")

# 4) Route guard: private IP / credentials / bad port / scheme aborted.
guard = LAST_CONTEXT["ctx"].guard
assert guard is not None
cases = {
    "https://shop.example/product/car.jpg": "continue",
    "data:image/png;base64,iVBORw0KGgo=": "continue",
    "blob:https://shop.example/abc": "continue",
    "https://127.0.0.1/admin": "abort",
    "https://private.example/secret": "abort",
    "https://user:pass@shop.example/x": "abort",
    "https://shop.example:8443/x": "abort",
    "file:///etc/passwd": "abort",
    "ws://shop.example/socket": "abort",
}
for url, expected in cases.items():
    route = FakeRoute(url)
    guard(route)
    assert route.action == expected, (url, route.action)
print("route guard OK")

# 5) Captcha/block page: reported blocked, no screenshot for search.
PAGE_DATA = {**PRODUCT_DATA, "title": "Security Check",
             "bodyText": "Please verify you are human to continue",
             "captcha": True}
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is False and r["errorCode"] == "blocked", r
assert r["captureMethod"] == "patchright-blocked", r
assert "imageBase64" not in r, r
PAGE_DATA = PRODUCT_DATA
print("captcha page blocked OK")

# 5b) Cloudflare interstitial that never clears: blocked, no
# screenshot of the "Just a moment..." page sent for image search.
PAGE_DATA = {**PRODUCT_DATA, "title": "Just a moment...",
             "bodyText": "Enable JavaScript and cookies to continue",
             "captcha": False, "imgs": []}
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/car-1",
                       browser_fallback=True)
assert r["ok"] is False and r["errorCode"] == "blocked", r
assert r["captureMethod"] == "patchright-blocked", r
assert "imageBase64" not in r, r
PAGE_DATA = PRODUCT_DATA
print("cloudflare interstitial blocked OK")

# 6) Legacy ENABLE_CLOAK_FALLBACK=0 disables; new name wins over legacy.
reset(static_blocked)
os.environ["ENABLE_CLOAK_FALLBACK"] = "0"
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["errorCode"] == "blocked" and not PATCHRIGHT_LAUNCHES, r
os.environ["ENABLE_BROWSER_FALLBACK"] = "1"
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is True and len(PATCHRIGHT_LAUNCHES) == 1, r
os.environ.pop("ENABLE_BROWSER_FALLBACK", None)
os.environ.pop("ENABLE_CLOAK_FALLBACK", None)
print("enable flags + legacy alias OK")

# 7) Cloak engine: still requires a key; with key it captures as cloak-*.
os.environ["BROWSER_ENGINE"] = "cloak"
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["errorCode"] == "blocked" and not CLOAK_LAUNCHES, r
os.environ["ENABLE_BROWSER_FALLBACK"] = "1"  # explicit on, still no key
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["errorCode"] == "blocked" and not CLOAK_LAUNCHES, r
os.environ.pop("ENABLE_BROWSER_FALLBACK", None)
os.environ["CLOAKBROWSER_LICENSE_KEY"] = "fake-test-license-key"
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is True and r["browserEngine"] == "cloak", r
assert r["captureMethod"] == "cloak-element", r
assert len(CLOAK_LAUNCHES) == 1
assert CLOAK_LAUNCHES[0]["license_key"] == "fake-test-license-key"
assert not PATCHRIGHT_LAUNCHES
os.environ.pop("BROWSER_ENGINE", None)
os.environ.pop("CLOAKBROWSER_LICENSE_KEY", None)
print("cloak engine optional + key required OK")

# 8) Missing patchright package / browser binary: static error, no crash.
_real_loader = bc._load_patchright_module


def missing_loader():
    raise ImportError("No module named 'patchright'")


bc._load_patchright_module = missing_loader
try:
    reset(static_blocked)
    r = ep.extract_product("https://shop.example/product/remote-control-car-123")
    assert r["ok"] is False and r["errorCode"] == "blocked", r
    assert not PATCHRIGHT_LAUNCHES
finally:
    bc._load_patchright_module = _real_loader
reset(static_blocked)
PATCHRIGHT_ERROR[0] = Exception(
    "Executable doesn't exist at /opt/shop-worker/browsers/chromium; "
    "please run patchright install")
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is False and r["errorCode"] == "blocked", r
PATCHRIGHT_ERROR[0] = None
print("missing package/binary graceful OK")

# 9) Proxy env becomes a Playwright proxy dict; channel honored.
os.environ["BROWSER_PROXY"] = "http://user:p%40ss@proxy.example:8080"
os.environ["PATCHRIGHT_CHANNEL"] = "chrome"
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is True, r
_kwargs = PATCHRIGHT_LAUNCHES[0][1]
assert _kwargs["channel"] == "chrome", _kwargs
assert _kwargs["proxy"] == {"server": "http://proxy.example:8080",
                            "username": "user", "password": "p@ss"}, _kwargs
assert "p@ss" not in str(r) and "proxy.example" not in str(r)
os.environ.pop("BROWSER_PROXY", None)
os.environ.pop("PATCHRIGHT_CHANNEL", None)
print("proxy dict + channel OK")

# 10) handle_extract_request passes browserFallback through.
reset(static_ok)
code, obj = ep.handle_extract_request(
    {"url": "https://shop.example/product/static-thing-1",
     "browserFallback": True})
assert code == 200 and obj["ok"] and obj.get("imageBase64"), obj
assert obj["browserEngine"] == "patchright"
reset(static_ok)
code, obj = ep.handle_extract_request(
    {"url": "https://shop.example/product/static-thing-1",
     "browserFallback": "yes-please"})  # non-bool ignored -> auto
assert code == 200 and obj["ok"] and "imageBase64" not in obj, obj
print("handle_extract_request browserFallback OK")

print("BROWSER_CAPTURE_TEST_OK")
