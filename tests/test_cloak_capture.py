#!/usr/bin/env python3
"""CloakBrowser fallback tests with a fake cloakbrowser module.

No network, no real browser/binary, no license signup: a fake module
is injected into sys.modules and DNS/static fetch are stubbed.
Covers: 1688 host excluded, fallback only on blocked/no-photo/timeout
(or explicit force), screenshot base64 returned, route guard blocks
private-IP/credential/non-http requests, captcha page -> blocked, and
missing package/license gracefully returns the static error.
Run: python3 tests/test_cloak_capture.py"""
import base64
import ipaddress
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

# Isolate from any real cloak config in the developer's shell.
for k in ("ENABLE_CLOAK_FALLBACK", "CLOAK_PROXY", "CLOAK_HEADLESS",
          "CLOAK_HUMANIZE", "CLOAK_TIMEOUT_S", "CLOAK_GEOIP"):
    os.environ.pop(k, None)
os.environ["CLOAKBROWSER_LICENSE_KEY"] = "fake-test-license-key"

import extract_product as ep  # noqa: E402
import cloak_capture as cc  # noqa: E402

ELEMENT_JPEG = b"\xff\xd8\xff\xe0fake-element-jpeg"
VIEWPORT_JPEG = b"\xff\xd8\xff\xe0fake-viewport-jpeg"
LAUNCHES = []
PAGE_DATA = {}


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
        self.guard = None
        self.closed = False

    def route(self, pattern, handler):
        self.guard = handler

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


LAST_CONTEXT = {}


class FakeBrowser:
    def new_context(self, viewport=None):
        ctx = FakeContext()
        LAST_CONTEXT["ctx"] = ctx
        return ctx

    def close(self):
        pass


def fake_launch(**kwargs):
    LAUNCHES.append(kwargs)
    return FakeBrowser()


fake_cloak = types.ModuleType("cloakbrowser")
fake_cloak.launch = fake_launch
sys.modules["cloakbrowser"] = fake_cloak

# --- stub DNS: everything public except private.example ---
_real_public_ips = ep._public_ips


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
    LAUNCHES.clear()
    ep._rate_hits.clear()
    ep._fetch_page = static


# 1) 1688 host excluded even when static is blocked / forced.
reset(static_blocked)
r = ep.extract_product("https://detail.1688.com/offer/123.html")
assert r["ok"] is False and r["errorCode"] == "blocked" and not LAUNCHES, r
r = ep.extract_product("https://www.1688.com/item/1", browser_fallback=True)
assert r["errorCode"] == "blocked" and not LAUNCHES, r
assert cc.capture_product("https://detail.1688.com/offer/1.html") is None
assert cc.is_1688_host("detail.1688.com") and cc.is_1688_host("1688.com")
assert not cc.is_1688_host("not1688.com") and not cc.is_1688_host("1688.com.evil.example")
print("1688 excluded OK")

# 2) Fallback on blocked: screenshot base64 + imageUrl + alias returned.
reset(static_blocked)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is True, r
assert r["imageUrl"] == "https://img.shop.example/product/car.jpg", r
assert r["image"] == r["imageUrl"], r
assert base64.b64decode(r["imageBase64"]) == ELEMENT_JPEG, r
assert r["imageContentType"] == "image/jpeg"
assert r["captureMethod"] == "cloak-element", r
assert r["title"] == "Remote Control Car for Kids", r
assert len(LAUNCHES) == 1 and LAUNCHES[0]["headless"] is True
assert LAUNCHES[0]["humanize"] is True
assert LAUNCHES[0]["license_key"] == "fake-test-license-key"
assert "proxy" not in LAUNCHES[0]
print("fallback on blocked + screenshot base64 OK")

# 3) Fallback only on blocked/no-photo/timeout; force overrides success.
reset(static_ok)
r = ep.extract_product("https://shop.example/product/static-thing-1")
assert r["ok"] is True and r["image"] == r["imageUrl"] and not LAUNCHES, r
assert "imageBase64" not in r, r
r = ep.extract_product("https://shop.example/product/static-thing-1",
                       browser_fallback=False)
assert r["ok"] is True and not LAUNCHES, r
r = ep.extract_product("https://shop.example/product/static-thing-1",
                       browser_fallback=True)
assert r["ok"] is True and r.get("imageBase64") and len(LAUNCHES) == 1, r


def static_invalid(url, deadline):
    raise ep.ExtractError("invalid")


reset(static_invalid)
r = ep.extract_product("https://shop.example/product/x-1", browser_fallback=True)
assert r["errorCode"] == "invalid" and not LAUNCHES, r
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
assert "imageBase64" not in r, r
PAGE_DATA = PRODUCT_DATA
print("captcha page blocked OK")

# 6) Missing license: auto-off, static error returned, no launch.
reset(static_blocked)
os.environ.pop("CLOAKBROWSER_LICENSE_KEY", None)
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["ok"] is False and r["errorCode"] == "blocked" and not LAUNCHES, r
os.environ["ENABLE_CLOAK_FALLBACK"] = "1"  # explicit on, still no key
r = ep.extract_product("https://shop.example/product/remote-control-car-123")
assert r["errorCode"] == "blocked" and not LAUNCHES, r
os.environ.pop("ENABLE_CLOAK_FALLBACK", None)
print("missing license graceful OK")

# 7) Missing package: static error returned, no crash.
os.environ["CLOAKBROWSER_LICENSE_KEY"] = "fake-test-license-key"
_real_loader = cc._load_cloak_module


def missing_loader():
    raise ImportError("No module named 'cloakbrowser'")


cc._load_cloak_module = missing_loader
try:
    reset(static_blocked)
    r = ep.extract_product("https://shop.example/product/remote-control-car-123")
    assert r["ok"] is False and r["errorCode"] == "blocked" and not LAUNCHES, r
finally:
    cc._load_cloak_module = _real_loader
print("missing package graceful OK")

# 8) handle_extract_request passes browserFallback through.
reset(static_ok)
code, obj = ep.handle_extract_request(
    {"url": "https://shop.example/product/static-thing-1",
     "browserFallback": True})
assert code == 200 and obj["ok"] and obj.get("imageBase64"), obj
reset(static_ok)
code, obj = ep.handle_extract_request(
    {"url": "https://shop.example/product/static-thing-1",
     "browserFallback": "yes-please"})  # non-bool ignored -> auto
assert code == 200 and obj["ok"] and "imageBase64" not in obj, obj
print("handle_extract_request browserFallback OK")

print("CLOAK_CAPTURE_TEST_OK")
