#!/usr/bin/env python3
"""Skybuybd API extractor tests (mocked HTTP, no network).
Run: python3 tests/test_skybuybd.py"""
import json, os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
import extract_product as ep

URL = "https://skybuybd.com/product/abb-06540136577819"

# Decode: "abb-0" + digit+5 slug -> 1688 offer ID
assert ep.skybuybd_offer_id(URL) == "1095681022364"
assert ep.skybuybd_offer_id("https://www.skybuybd.com/product/abb-06540136577819/") == "1095681022364"
assert ep.skybuybd_offer_id("https://skybuybd.com/product/other-123") == ""
assert ep.skybuybd_offer_id("https://evil.com/product/abb-06540136577819") == ""
assert ep.skybuybd_offer_id("https://skybuybd.com.evil.com/product/abb-06540136577819") == ""
assert ep.skybuybd_offer_id("javascript:alert(1)") == ""
assert ep.skybuybd_offer_id("https://skybuybd.com/product/abb-0195514218935") == "640069763480"
assert ep.skybuybd_offer_id("https://skybuybd.com/product/abc-06540136577819") == "1095681022364"
assert ep.skybuybd_offer_id("https://skyone.global/product/abb-06540136577819") == "1095681022364"
assert ep.skybuybd_offer_id("https://www.skyone.global/product/abb-0195514218935") == "640069763480"
assert ep.skybuybd_offer_id("https://skyone.global.evil.com/product/abb-06540136577819") == ""
print("decode OK")

DESC = {"result": '<div id="offer-template-0">'
        '<img src="https://example.com/logo.png">'
        '<img src="https://cbu01.alicdn.com/img/ibank/O1CN01abc_!!123-0-cib.jpg">'
        '<img src="https://cbu01.alicdn.com/img/ibank/O1CN01def_!!123-0-cib.jpg">'
        '</div>'}
calls = []
def fake_fetch(scheme, host, port, path, deadline, extra_headers=None):
    calls.append((scheme, host, port, path, extra_headers))
    return 200, {"content-type": "application/json"}, json.dumps(DESC).encode()
orig_fetch, orig_ips = ep._fetch_once, ep._public_ips
ep._fetch_once = fake_fetch
ep._public_ips = lambda host, port, deadline: []
try:
    r = ep.extract_product(URL, browser_fallback=True)
    assert r["ok"] and r["captureMethod"] == "skybuybd-api", r
    assert r["offerId"] == "1095681022364", r
    assert r["imageUrl"].endswith("O1CN01def_!!123-0-cib.jpg"), r  # middle of 2
    assert len(r["images"]) == 2, r
    assert r["image"] == r["imageUrl"], r
    assert calls[0][:4] == ("https", "api.skybuybd.com", 443,
                      "/v1/customer/description/abb-1095681022364"), calls
    # bcode header required for some products (404 without it)
    assert calls[0][4]["bcode"] == ep._skybuybd_bcode("abb-1095681022364"), calls
    assert r["offerUrl"] == "https://detail.1688.com/offer/1095681022364.html", r
    print("api success OK", r["imageUrl"])

    # Non-200 description -> no-photo but offerId surfaced, no browser
    ep._fetch_once = lambda *a, **k: (404, {}, b'{"error":"not found"}')
    ep._fetch_page = lambda url, deadline: (_ for _ in ()).throw(ep.ExtractError("blocked"))
    r = ep.extract_product(URL, browser_fallback=True)
    assert not r["ok"] and r["errorCode"] == "no-photo", r
    assert r["offerId"] == "1095681022364" and r["captureMethod"] == "skybuybd-api", r
    print("non-200 offerId OK")

    # No alicdn images -> no-photo with offerId (browser skipped)
    ep._fetch_once = lambda *a, **k: (200, {}, json.dumps({"result": False}).encode())
    r = ep.extract_product(URL, browser_fallback=True)
    assert not r["ok"] and r["errorCode"] == "no-photo", r
    assert r["supplier"] == "1688" and r["code"] == "abb-1095681022364", r
    print("no-image offerId OK")

    # abc- = Taobao item: empty description -> no-photo, taobao fields
    assert ep.skybuybd_code("https://skyone.global/product/abc-0135375428339") == ("abc", "680820973884")
    seen = []
    def empty_fetch(scheme, host, port, path, deadline, extra_headers=None):
        seen.append(path)
        return 200, {}, json.dumps({"result": False}).encode()
    ep._fetch_once = empty_fetch
    r = ep.extract_product("https://skyone.global/product/abc-0135375428339",
                           browser_fallback=True)
    assert not r["ok"] and r["errorCode"] == "no-photo", r
    assert r["offerId"] == "680820973884" and r["supplier"] == "taobao", r
    assert r["code"] == "abc-680820973884", r
    assert r["offerUrl"] == "https://item.taobao.com/item.htm?id=680820973884", r
    assert r["captureMethod"] == "skyone-api", r
    assert seen == ["/v1/customer/description/abc-680820973884",
                    "/v1/customer/description/abb-680820973884"], seen
    print("abc taobao no-photo OK")

    # Kill switch
    os.environ["ENABLE_SKYBUYBD_API"] = "0"
    ep._fetch_once = fake_fetch
    calls.clear()
    r = ep.extract_product(URL, browser_fallback=False)
    assert not r["ok"] and calls == [], (r, calls)
    del os.environ["ENABLE_SKYBUYBD_API"]
    print("kill switch OK")
finally:
    ep._fetch_once, ep._public_ips = orig_fetch, orig_ips

# skyone.global: same backend, own captureMethod + kill switch
ep._fetch_once = fake_fetch
ep._public_ips = lambda host, port, deadline: []
try:
    calls.clear()
    r = ep.extract_product("https://skyone.global/product/abb-06540136577819",
                           browser_fallback=True)
    assert r["ok"] and r["captureMethod"] == "skyone-api", r
    assert r["offerId"] == "1095681022364" and r["host"] == "skyone.global", r
    assert calls and calls[0][1] == "api.skybuybd.com", calls
    os.environ["ENABLE_SKYONE_API"] = "0"
    calls.clear()
    ep._fetch_page = lambda url, deadline: (_ for _ in ()).throw(ep.ExtractError("blocked"))
    r = ep.extract_product("https://skyone.global/product/abb-06540136577819",
                           browser_fallback=False)
    assert not r["ok"] and calls == [], (r, calls)
    del os.environ["ENABLE_SKYONE_API"]
    print("skyone OK")
finally:
    ep._fetch_once, ep._public_ips = orig_fetch, orig_ips

print("SKYBUYBD_TEST_OK")
