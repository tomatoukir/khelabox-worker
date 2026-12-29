#!/usr/bin/env python3
"""ShopWorker external product-link extractor (worker server).

Mason's design (2026-12-29): the main site sends a product link from
another shop to the worker; the worker visits that page and finds the
product photo + title; the main site then image-searches the supplier
API with that photo (one explicit call, cached repeats cost 0).

Why a separate module: supplier_proxy.py exists only on the worker
(src/supplier_proxy.py) and was NOT reachable over SSH from
the dev VM when this was written, so this file is a self-contained,
stdlib-only module the parent can merge into the live proxy WITHOUT
risking the supplier logic. Two deploy options:

  A) Merge into supplier_proxy.py (preferred, one service on :8788):
       from extract_product import handle_extract_request
     and in the POST handler, after the existing X-Worker-Token check:
       if self.path == "/extract-product":
           code, obj = handle_extract_request(body)   # parsed JSON dict
           return self.send_json(code, obj)
     Copy this file next to supplier_proxy.py (src/).

  B) Run standalone (own port, token from env, fail-closed):
       WORKER_TOKEN=... EXTRACT_PORT=8789 python3 extract_product.py
     then set WORKER_EXTRACT_URL=http://127.0.0.1:8789 on the site
     (lib/externallink.ts prefers it over WORKER_SUPPLIER_URL).

No secrets in this file. The token is only ever read from the
environment in standalone mode; merged mode reuses the proxy's check.

SSRF safety (the URL is customer-supplied, so treat it as hostile):
  - http/https only, no credentials, ports 80/443 only
  - DNS resolved first; EVERY answer must be a public IP (private /
    loopback / link-local / reserved / multicast / CGNAT / metadata
    169.254.169.254 all blocked); the TCP connection is pinned to a
    validated IP with TLS SNI + certificate check against the real
    hostname, so DNS rebinding between check and connect cannot work
  - redirects <= 5, each hop re-validated the same way
  - ~12s total deadline, response body capped at 2MB, HTML only
    (a direct image URL is accepted as its own product photo)
  - bot walls: by default a 401/403/429 (e.g. Cloudflare on ali2bd,
    verified 2026-12-29) returns errorCode "blocked" plus a
    slug-derived title so the site can keyword-search instead. ONLY
    when the operator installs the browser capture fallback (see
    browser_capture.py; Patchright by default, free/no key,
    Camoucat free patched Firefox, or CloakBrowser with a key) does a blocked/no-photo/timeout
    non-1688 link fall back to a rendered browser capture, returning the
    product imageUrl + a JPEG screenshot (imageBase64) for the main
    site to run its existing 1688 image search. 1688 links never use
    the browser (the main site's 1688 API path already handles them),
    and invalid/SSRF-rejected URLs are never handed to it either.
  - STATELESS (2026-12-29): no cache here; the main VPS owns the 6h
    link cache (external-link-cache.json) and only sends cache misses.
    Global rate limit + a small concurrency cap so the worker cannot
    be used as a fetch cannon
"""
import base64
import gzip
import html as html_mod
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOTAL_DEADLINE_S = 12.0
MAX_BODY = 2_000_000
MAX_REDIRECTS = 5
RATE_LIMIT_PER_MIN = 30
MAX_CONCURRENT = 4

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")

_rate_hits = []
_rate_lock = threading.Lock()
_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT)


class ExtractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code  # blocked | no-photo | invalid | timeout


# ---------------------------------------------------------------- slug
_SLUG_STOP = {
    "product", "products", "item", "items", "detail", "details", "shop",
    "store", "buy", "online", "price", "bd", "bangladesh", "html", "htm",
    "php", "aspx", "jsp", "p", "dp", "gp", "en", "www", "index", "page",
    "view", "goods", "offer", "sku", "id", "ref", "the", "and", "for",
    "with", "new", "best", "sale", "offer-price",
}


def slug_title(url):
    """Human title from the URL path, e.g.
    /product/remote-control-car-for-kids-12345 -> 'Remote control car
    for kids'. Empty string when the slug carries no real words; the
    site only keyword-falls-back when this is non-empty."""
    try:
        path = urllib.parse.urlsplit(url).path
    except Exception:
        return ""
    segments = [urllib.parse.unquote(s) for s in path.split("/") if s]
    # Prefer the longest descriptive segment (usually the product slug,
    # sometimes the last one is just an id).
    best = ""
    for seg in segments:
        seg = re.sub(r"\.(html?|php|aspx|jsp)$", "", seg, flags=re.I)
        words = [w for w in re.split(r"[-_+.\s]+", seg) if w]
        words = [w for w in words
                 if not w.isdigit() and len(w) >= 2
                 and w.lower() not in _SLUG_STOP
                 and not re.fullmatch(r"[0-9a-f]{8,}", w, re.I)
                 and not re.fullmatch(r"[a-z]{1,3}\d{2,}", w, re.I)
                 and not (len(w) >= 6 and any(c.isdigit() for c in w) and any(c.isalpha() for c in w))]
        cand = " ".join(words)
        if len(cand) > len(best):
            best = cand
    words = best.split()
    if len(words) < 2 or len(best) < 6:
        return ""
    title = " ".join(words[:14])[:140].strip()
    return title[:1].upper() + title[1:]


# ------------------------------------------------------------- SSRF core
def _validate_url(url):
    """Return (scheme, host, port, path_qs) or raise ExtractError."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except Exception:
        raise ExtractError("invalid")
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ExtractError("invalid")
    if parts.username or parts.password:
        raise ExtractError("invalid")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host or "." not in host and host != "localhost":
        # Bare intranet names / single labels are never product shops.
        raise ExtractError("invalid")
    try:
        port = parts.port
    except ValueError:
        raise ExtractError("invalid")
    if port is None:
        port = 443 if scheme == "https" else 80
    if port not in (80, 443):
        raise ExtractError("invalid")
    try:
        host_ascii = host.encode("idna").decode("ascii")
    except Exception:
        raise ExtractError("invalid")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return scheme, host_ascii, port, path


def _public_ips(host, port, deadline):
    """Resolve and require EVERY answer to be a public IP."""
    # Literal IPs skip DNS but get the same public check.
    try:
        literal = ipaddress.ip_address(host)
        answers = [literal]
    except ValueError:
        timeout = max(0.5, deadline - time.time())
        old = socket.getdefaulttimeout()
        socket.setdefaulttimeout(timeout)
        try:
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            raise ExtractError("invalid")
        except (socket.timeout, TimeoutError):
            raise ExtractError("timeout")
        finally:
            socket.setdefaulttimeout(old)
        answers = []
        for info in infos:
            try:
                answers.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                raise ExtractError("invalid")
    if not answers:
        raise ExtractError("invalid")
    for ip in answers:
        # is_global is False for private/loopback/link-local/reserved/
        # multicast/CGNAT/documentation ranges; belt-and-braces anyway.
        if (not ip.is_global or ip.is_private or ip.is_loopback
                or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified):
            raise ExtractError("invalid")
    # Prefer IPv4 (worker egress is IPv4; v6-only hosts still tried).
    answers.sort(key=lambda ip: 0 if ip.version == 4 else 1)
    return answers


def _read_capped(sock_file, limit):
    chunks, total = [], 0
    while total <= limit:
        chunk = sock_file.read(min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)[:limit]


def _fetch_once(scheme, host, port, path, deadline, extra_headers=None):
    """One HTTP request to a pinned, validated IP.
    Returns (status, headers dict lower-cased, body bytes capped)."""
    ips = _public_ips(host, port, deadline)
    last_err = None
    for ip in ips[:3]:
        remaining = deadline - time.time()
        if remaining <= 0.3:
            raise ExtractError("timeout")
        raw = None
        try:
            raw = socket.create_connection((str(ip), port),
                                           timeout=remaining)
            raw.settimeout(max(0.5, deadline - time.time()))
            if scheme == "https":
                ctx = ssl.create_default_context()
                # SNI + hostname verification against the real host,
                # even though TCP goes to the pinned IP.
                sock = ctx.wrap_socket(raw, server_hostname=host)
            else:
                sock = raw
            host_header = host if port in (80, 443) else f"{host}:{port}"
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host_header}\r\n"
                f"User-Agent: {USER_AGENT}\r\n"
                "Accept: text/html,application/xhtml+xml,*/*;q=0.8\r\n"
                "Accept-Language: en-US,en;q=0.9\r\n"
                "Accept-Encoding: identity\r\n"
            )
            for hk, hv in (extra_headers or {}).items():
                hk = re.sub(r"[^A-Za-z0-9-]", "", str(hk))
                hv = re.sub(r"[\r\n]", "", str(hv))
                if hk and hv:
                    req += f"{hk}: {hv}\r\n"
            req += "Connection: close\r\n\r\n"
            sock.sendall(req.encode("ascii", "ignore"))
            f = sock.makefile("rb")
            status_line = f.readline(8192).decode("iso-8859-1", "replace")
            m = re.match(r"HTTP/\d\.\d\s+(\d{3})", status_line)
            if not m:
                raise ExtractError("blocked")
            status = int(m.group(1))
            headers = {}
            for _ in range(100):
                line = f.readline(16384)
                if line in (b"\r\n", b"\n", b""):
                    break
                if b":" in line:
                    k, v = line.split(b":", 1)
                    headers[k.strip().lower().decode("iso-8859-1")] = \
                        v.strip().decode("iso-8859-1")
            body = b""
            if status not in (204, 304) and not (100 <= status < 200):
                if "chunked" in headers.get("transfer-encoding", "").lower():
                    body = _read_chunked(f, MAX_BODY)
                else:
                    try:
                        length = int(headers.get("content-length") or 0)
                    except ValueError:
                        length = 0
                    # Cap regardless of the advertised length: og tags
                    # live in <head>, the first 2MB is plenty.
                    body = _read_capped(f, MAX_BODY if not length
                                        else min(length, MAX_BODY))
            if headers.get("content-encoding", "").lower() == "gzip" and body:
                try:
                    body = gzip.decompress(body)[:MAX_BODY]
                except Exception:
                    pass
            sock.close()
            return status, headers, body
        except ExtractError:
            raise
        except (socket.timeout, TimeoutError, ssl.SSLError) as e:
            last_err = e
            if isinstance(e, (socket.timeout, TimeoutError)):
                raise ExtractError("timeout")
            # TLS failure on one IP: try the next, else blocked.
            continue
        except OSError as e:
            last_err = e
            continue
        finally:
            try:
                if raw is not None:
                    raw.close()
            except Exception:
                pass
    raise ExtractError("blocked" if last_err else "invalid")


def _read_chunked(f, limit):
    out = bytearray()
    while len(out) <= limit:
        size_line = f.readline(8192).strip().split(b";")[0]
        try:
            size = int(size_line or b"0", 16)
        except ValueError:
            break
        if size <= 0:
            break
        chunk = f.read(min(size, limit + 1 - len(out)))
        if not chunk:
            break
        out.extend(chunk)
        if len(chunk) < size:
            break
        f.readline(8192)  # trailing CRLF
    return bytes(out[:limit])


def _fetch_page(url, deadline):
    """Follow <=5 redirects, re-validating every hop.
    Returns (final_url, content_type, body)."""
    current = url
    for hop in range(MAX_REDIRECTS + 1):
        scheme, host, port, path = _validate_url(current)
        status, headers, body = _fetch_once(scheme, host, port, path,
                                            deadline)
        if status in (301, 302, 303, 307, 308):
            loc = headers.get("location", "")
            if not loc or hop == MAX_REDIRECTS:
                raise ExtractError("blocked")
            current = urllib.parse.urljoin(current, loc)
            continue
        if status in (401, 403, 429):
            # Bot wall / login wall (Cloudflare etc.): never bypass.
            raise ExtractError("blocked")
        if status in (404, 410):
            raise ExtractError("invalid")
        if status >= 500:
            raise ExtractError("blocked")
        if status != 200:
            raise ExtractError("blocked")
        return current, headers.get("content-type", "").lower(), body
    raise ExtractError("blocked")


# -------------------------------------------------------------- parsing
class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}          # property/name -> content (first wins)
        self.title = ""
        self.h1 = ""
        self.image_src = ""
        self.imgs = []          # dicts: src, srcset, alt, width, height
        self.jsonld = []
        self._capture = None    # "title" | "h1" | "jsonld"
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").strip().lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"].strip()
        elif tag == "link":
            if "image_src" in a.get("rel", "").lower() and a.get("href"):
                self.image_src = a["href"].strip()
        elif tag == "img":
            src = (a.get("src") or a.get("data-src")
                   or a.get("data-lazy-src") or a.get("data-original")
                   or "").strip()
            if src or a.get("srcset"):
                self.imgs.append({
                    "src": src, "srcset": a.get("srcset", ""),
                    "alt": a.get("alt", ""),
                    "width": a.get("width", ""), "height": a.get("height", ""),
                })
        elif tag in ("title", "h1") and not getattr(self, tag):
            self._capture, self._buf = tag, []
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self._capture, self._buf = "jsonld", []

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._capture == tag or (self._capture == "jsonld"
                                    and tag == "script"):
            text = "".join(self._buf).strip()
            if self._capture == "jsonld":
                if text:
                    self.jsonld.append(text[:200_000])
            elif text:
                setattr(self, self._capture, text)
            self._capture, self._buf = None, []


def _jsonld_product(blocks):
    """First Product-ish name/image found in JSON-LD blocks."""
    name, image = "", ""

    def walk(node, depth=0):
        nonlocal name, image
        if depth > 8 or (name and image):
            return
        if isinstance(node, dict):
            typ = str(node.get("@type", "")).lower()
            if "product" in typ or node.get("image"):
                if not name and isinstance(node.get("name"), str):
                    name = node["name"].strip()
                img = node.get("image")
                if not image:
                    if isinstance(img, str):
                        image = img.strip()
                    elif isinstance(img, list) and img:
                        first = img[0]
                        image = (first.strip() if isinstance(first, str)
                                 else str(first.get("url", "")).strip()
                                 if isinstance(first, dict) else "")
                    elif isinstance(img, dict):
                        image = str(img.get("url", "")).strip()
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node:
                walk(v, depth + 1)

    for block in blocks:
        try:
            walk(json.loads(block))
        except Exception:
            continue
        if name and image:
            break
    return name, image


_BAD_IMG = re.compile(
    r"(logo|favicon|icon|sprite|avatar|placeholder|blank|pixel|[_/-]og[_/-]|share[-_]?image|social[-_]?share|default[-_]?(image|og)|"
    r"tracking|spinner|loading|badge|banner-ad|watermark)", re.I)
_IMG_EXT = re.compile(r"\.(jpe?g|png|webp|avif)(\?|$)", re.I)


def _srcset_best(srcset):
    best, best_w = "", -1
    for part in (srcset or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0
        if len(bits) > 1:
            m = re.match(r"(\d+)w", bits[1])
            if m:
                w = int(m.group(1))
        if w >= best_w:
            best, best_w = bits[0], w
    return best, best_w


def _image_candidates(parser, ld_image, title):
    """(score, url) list, best first. og/twitter/JSON-LD outrank <img>."""
    out = []

    def add(score, url):
        if url:
            out.append((score, url.strip()))

    add(100, parser.meta.get("og:image:secure_url")
        or parser.meta.get("og:image"))
    add(95, ld_image)
    add(90, parser.meta.get("twitter:image")
        or parser.meta.get("twitter:image:src"))
    add(85, parser.image_src)
    title_words = {w.lower() for w in re.split(r"\W+", title) if len(w) > 3}
    for img in parser.imgs[:80]:
        src, srcset_w = _srcset_best(img["srcset"])
        url = src or img["src"]
        if not url:
            continue
        score = 40
        try:
            w, h = int(img["width"] or 0), int(img["height"] or 0)
        except ValueError:
            w = h = 0
        if w >= 300 or h >= 300 or srcset_w >= 600:
            score += 20
        elif (0 < w < 80) or (0 < h < 80):
            score -= 30
        if _IMG_EXT.search(url):
            score += 5
        if re.search(r"(product|item|goods|upload|media|catalog)", url, re.I):
            score += 8
        alt_words = {w.lower() for w in re.split(r"\W+", img["alt"])
                     if len(w) > 3}
        if title_words and alt_words & title_words:
            score += 12
        out.append((score, url.strip()))
    # Dedupe keeping the best score, drop obvious non-product art.
    best = {}
    for score, url in out:
        low = url.lower()
        if low.startswith("data:") or ".svg" in low or _BAD_IMG.search(low):
            continue
        if re.search(r"[_/-](\d{1,3})x(\d{1,3})([._/-]|$)", low):
            m = re.search(r"[_/-](\d{1,3})x(\d{1,3})([._/-]|$)", low)
            if int(m.group(1)) < 150 and int(m.group(2)) < 150:
                continue
        if url not in best or score > best[url]:
            best[url] = score
    return sorted(((score, url) for url, score in best.items()),
                  key=lambda kv: -kv[0])


def _clean_title(text):
    text = html_mod.unescape(re.sub(r"\s+", " ", text or "")).strip()
    # Drop a trailing " | Shop Name" / " - Shop Name" site suffix when
    # the remaining title is still descriptive.
    parts = re.split(r"\s+[|\-–—]\s+", text)
    if len(parts) > 1 and len(parts[0]) >= 12:
        text = parts[0]
    return text[:200].strip()


def _valid_image_url(raw, base_url, deadline):
    """Absolute, http(s), public host. Returns URL or ''."""
    try:
        url = urllib.parse.urljoin(base_url, raw)
        scheme, host, port, _ = _validate_url(url)
        _public_ips(host, port, deadline)
    except ExtractError:
        return ""
    return url[:1000]


# ---------------------------------------------------------- skybuybd API
# skybuybd.com product pages sit behind a Cloudflare challenge that
# blocks datacenter IPs (verified 2026-12-29: Patchright/Chrome and
# Camoucat both blocked proxy-free), but their public API host is not
# challenged. The product code is an encoded 1688 offer ID: their JS
# builds the slug as "abb-0" + each offer digit shifted +5 mod 10, so
# decoding is digit-5. GET api.skybuybd.com/v1/customer/description/
# abb-<offerId> returns JSON whose "result" is the 1688 description
# HTML with alicdn product images. No auth, but the web client's
# public "bcode" header is required for some products (verified
# 2026-12-29: abb-640069763480 404s without it, 200 with it; the
# shoe product worked either way). bcode is obfuscation, not a
# secret: reversed base64 of the lowercased code with len%9 inserted
# after the first character (their JS bundle, function ap).
# Host is hard-coded; the
# only user input is validated digits, fetched via the same pinned-IP
# SSRF-safe path as every other fetch.
# skyone.global is the same operator/backend (verified 2026-12-29:
# same api.skybuybd.com base, same abb-0 encoding, same description
# + bcode call in its JS bundle, product pages Cloudflare-403).
_SKY_SITES = {
    "skybuybd.com": ("skybuybd-api", "https://skybuybd.com",
                     "ENABLE_SKYBUYBD_API"),
    "www.skybuybd.com": ("skybuybd-api", "https://skybuybd.com",
                         "ENABLE_SKYBUYBD_API"),
    "skyone.global": ("skyone-api", "https://skyone.global",
                      "ENABLE_SKYONE_API"),
    "www.skyone.global": ("skyone-api", "https://skyone.global",
                          "ENABLE_SKYONE_API"),
}
_SKYBUYBD_HOSTS = tuple(_SKY_SITES)
_SKYBUYBD_API_HOST = "api.skybuybd.com"
_SKYBUYBD_PATH = re.compile(r"^/product/(abb|abc)-0(\d{7,19})/?$")


def skybuybd_code(url):
    """(prefix, decoded ID) for a skybuybd/skyone product URL.

    abb- = 1688 offer ID; abc- = Taobao/Tmall item ID (their JS maps
    taobao.com/detail.tmall.com id= to abc-, 1688 offer/ to abb-,
    verified 2026-12-29). Returns ('', '') when not a product URL."""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
    except Exception:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return "", ""
    if (parts.hostname or "").lower() not in _SKYBUYBD_HOSTS:
        return "", ""
    m = _SKYBUYBD_PATH.match(parts.path or "")
    if not m:
        return "", ""
    # Slug is "abb-0" + encoded offer ID; the 0 is always a prefix,
    # whatever the offer ID length (12-digit offers broke when only
    # 14-digit slugs were stripped, verified 2026-12-29).
    offer = "".join(str((int(d) - 5) % 10) for d in m.group(2))
    if offer.startswith("0") or not (8 <= len(offer) <= 16):
        return "", ""
    return m.group(1), offer


def skybuybd_offer_id(url):
    """Decoded supplier ID for a skybuybd/skyone product URL, else ''."""
    return skybuybd_code(url)[1]


def _skybuybd_bcode(code):
    t = base64.b64encode(code.lower().encode()).decode()
    return (t[:1] + str(len(code) % 9) + t[1:])[::-1]


def _skybuybd_extract(url, base, deadline):
    """Result dict on success, None to fall through to normal paths.
    Serves skybuybd.com and skyone.global (same backend)."""
    host = (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    method, origin, env_name = _SKY_SITES.get(host, (None, None, None))
    if not method:
        return None
    if os.environ.get(env_name, "1").strip() == "0":
        return None
    if os.environ.get("ENABLE_SKYBUYBD_API", "1").strip() == "0":
        return None  # master kill switch covers both sites
    prefix, offer_id = skybuybd_code(url)
    if not offer_id:
        return None
    supplier = "taobao" if prefix == "abc" else "1688"
    offer_url = (f"https://item.taobao.com/item.htm?id={offer_id}"
                 if prefix == "abc" else
                 f"https://detail.1688.com/offer/{offer_id}.html")
    platform = "skyone" if "skyone" in host else "skybuy"
    # Try the link's own prefix first, then the other: abc- (Taobao)
    # descriptions are usually empty (result:false, verified
    # 2026-12-29 for abc-680820973884), abb- sometimes has images.
    desc = ""
    for pfx in (prefix, "abb" if prefix == "abc" else "abc"):
        code = f"{pfx}-{offer_id}"
        try:
            status, _headers, body = _fetch_once(
                "https", _SKYBUYBD_API_HOST, 443,
                f"/v1/customer/description/{code}",
                min(deadline, time.time() + 10.0),
                extra_headers={"bcode": _skybuybd_bcode(code),
                               "Origin": origin,
                               "platform": platform})
            if status != 200:
                continue
            payload = json.loads(body.decode("utf-8", "replace"))
            result = payload.get("result") if isinstance(payload, dict) else ""
            if isinstance(result, str) and result:
                desc = result
                break
        except Exception:
            continue
    parser = _PageParser()
    if desc:
        try:
            parser.feed(desc)
        except Exception:
            desc = ""
    images = []
    for img in parser.imgs:
        src = (img.get("src") or "").strip()
        if "alicdn.com" not in src.lower() or src in images:
            continue
        valid = _valid_image_url(src, url, deadline)
        if valid:
            images.append(valid)
    if not images:
        # No description images (typical for abc-/Taobao products:
        # detail data is SSR-only behind Cloudflare, no public API
        # route found 2026-12-29). Surface the exact supplier ID so
        # the main site can look it up, and skip the doomed browser.
        return {**base, "ok": False, "errorCode": "no-photo",
                "offerId": offer_id, "offerUrl": offer_url,
                "supplier": supplier, "code": f"{prefix}-{offer_id}",
                "captureMethod": method}
    # Description images are detail-page art: factory promos first,
    # product photos in the middle, size charts last (verified
    # 2026-12-29: image 0 was a factory banner and image-search
    # matched junk; the middle image was the product). Pick the
    # middle as imageUrl and return all as images so the main site
    # can retry others. Best path remains offerId -> supplier API.
    image_url = images[len(images) // 2]
    return {**base, "ok": True, "title": base.get("slugTitle", ""),
            "imageUrl": image_url, "images": images,
            "offerId": offer_id, "offerUrl": offer_url,
            "supplier": supplier, "code": f"{prefix}-{offer_id}",
            "captureMethod": method}


# ------------------------------------------------------------ public API
def _extract_static(url):
    """Static (no-browser) extraction. Never raises."""
    url = str(url or "").strip()[:1000]
    slug = slug_title(url)
    host = ""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        pass
    base = {"ok": False, "title": "", "image": "", "imageUrl": "",
            "finalUrl": url, "host": host, "cached": False,
            "slugTitle": slug}

    now = time.time()
    with _rate_lock:
        _rate_hits[:] = [t for t in _rate_hits if now - t < 60]
        if len(_rate_hits) >= RATE_LIMIT_PER_MIN:
            return {**base, "errorCode": "rate-limited"}
        _rate_hits.append(now)

    if not _semaphore.acquire(timeout=3):
        return {**base, "errorCode": "rate-limited"}
    try:
        deadline = time.time() + TOTAL_DEADLINE_S
        skybuy = _skybuybd_extract(url, base, deadline)
        if skybuy is not None:
            result = skybuy
            result["image"] = result.get("imageUrl", "")
            return result
        final_url, content_type, body = _fetch_page(url, deadline)
        final_host = (urllib.parse.urlsplit(final_url).hostname or "").lower()
        if content_type.startswith("image/"):
            # Pasted a direct photo link: it is its own product photo.
            result = {**base, "ok": True, "title": slug,
                      "imageUrl": final_url, "finalUrl": final_url,
                      "host": final_host}
        elif "html" in content_type or not content_type:
            charset = "utf-8"
            m = re.search(r"charset=([\w-]+)", content_type)
            if m:
                charset = m.group(1)
            text = body.decode(charset, "replace")
            parser = _PageParser()
            try:
                parser.feed(text)
            except Exception:
                pass
            ld_name, ld_image = _jsonld_product(parser.jsonld)
            title = _clean_title(
                parser.meta.get("og:title") or ld_name
                or parser.meta.get("twitter:title")
                or parser.title or parser.h1)
            # JS shop shells (MoveOn) serve generic title + generic og
            # art; slug title is the real product name then.
            if title.lower() in ("product details", "product detail",
                                 "home", "shop", "store", "products") or len(title) < 12:
                title = slug or title
            image_url = ""
            for _score, cand in _image_candidates(parser, ld_image, title):
                image_url = _valid_image_url(cand, final_url, deadline)
                if image_url:
                    break
            if not image_url:
                result = {**base, "errorCode": "no-photo", "title": title,
                          "finalUrl": final_url, "host": final_host}
            else:
                result = {**base, "ok": True, "title": title or slug,
                          "imageUrl": image_url, "finalUrl": final_url,
                          "host": final_host}
        else:
            result = {**base, "errorCode": "no-photo",
                      "finalUrl": final_url, "host": final_host}
    except ExtractError as e:
        result = {**base, "errorCode": e.code}
    except Exception:
        result = {**base, "errorCode": "blocked"}
    finally:
        _semaphore.release()

    result["image"] = result.get("imageUrl", "")
    # No caching here: main VPS stores the result for 6h.
    return result


_FALLBACK_ERRORS = ("blocked", "no-photo", "timeout")


def extract_product(url, browser_fallback=None):
    """Never raises. Returns the dict the site consumes.

    Static extraction first. The optional browser capture
    (browser_capture.py, lazy import; Patchright default,
    Camoucat/CloakBrowser optional) runs only for non-1688 hosts when
    static fails with blocked/no-photo/timeout, or when the caller
    explicitly forces it with browser_fallback=True; False disables
    it for this request. When capture is unavailable (package/binary
    missing, cloak license missing, disabled, 1688 host) the static
    result is returned unchanged (Camoucat unavailability first falls
    back to Patchright inside capture_product). A successful capture adds
    imageBase64 (JPEG screenshot, preferred by the main site's 1688
    image search), imageContentType, captureMethod and browserEngine
    alongside the usual fields."""
    result = _extract_static(url)
    if browser_fallback is False:
        return result
    if result.get("captureMethod") in ("skybuybd-api", "skyone-api"):
        return result  # API already resolved it; never spend a browser
    forced = browser_fallback is True
    if result.get("errorCode") in ("invalid", "rate-limited"):
        return result  # SSRF-rejected / throttled: never reach the browser
    if not forced and result.get("errorCode") not in _FALLBACK_ERRORS:
        return result
    host = (result.get("host") or "").lower()
    try:
        from browser_capture import (browser_enabled, capture_product,
                                     is_1688_host)
    except Exception:
        return result
    if is_1688_host(host) or not browser_enabled():
        return result
    try:
        captured = capture_product(url, slug=result.get("slugTitle", ""))
    except Exception:
        return result
    if not captured:
        return result
    if captured.get("ok"):
        if not captured.get("title"):
            captured["title"] = result.get("title") or captured.get("slugTitle", "")
        captured["image"] = captured.get("imageUrl", "")
        return captured
    # Capture failed: keep a good static result, else surface the
    # capture error (still carries slugTitle for keyword fallback).
    if result.get("ok"):
        return result
    if captured.get("errorCode") == "rate-limited":
        return result
    captured.setdefault("title", result.get("title", ""))
    captured["image"] = captured.get("imageUrl", "")
    return captured


def handle_extract_request(body):
    """(status, obj) for POST /extract-product. Caller checks the
    worker token first (merged mode) — see module docstring.
    Optional body field browserFallback (bool): true forces the
    browser capture for non-1688 links, false disables it."""
    if not isinstance(body, dict) or not str(body.get("url") or "").strip():
        return 400, {"ok": False, "errorCode": "invalid", "slugTitle": ""}
    fallback = body.get("browserFallback")
    result = extract_product(body["url"],
                             browser_fallback=fallback if isinstance(fallback, bool) else None)
    if result.get("errorCode") == "rate-limited":
        return 429, result
    return 200, result


# ------------------------------------------------------- standalone mode
class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            try:
                from browser_capture import (browser_enabled, browser_engine,
                                             browser_headless, cloak_enabled)
                browser = browser_enabled()
                engine = browser_engine()
                cloak = cloak_enabled()
                headless = browser_headless()
            except Exception:
                browser, engine, cloak, headless = False, "", False, True
            self._send(200, {"ok": True, "engine": "extract-product",
                             "stateless": True, "browserFallback": browser,
                             "browserEngine": engine,
                             "browserHeadless": headless,
                             "cloakFallback": cloak})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        token = os.environ.get("WORKER_TOKEN") or \
            os.environ.get("WORKER_TOKEN") or ""
        if not token or self.headers.get("X-Worker-Token") != token:
            return self._send(401, {"ok": False, "errorCode": "invalid"})
        if self.path != "/extract-product":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                return self._send(413, {"ok": False, "errorCode": "invalid"})
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"ok": False, "errorCode": "invalid"})
        code, obj = handle_extract_request(body)
        self._send(code, obj)


if __name__ == "__main__":
    port = int(os.environ.get("EXTRACT_PORT", "8789"))
    print(f"[extract-product] listening 127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), _Handler).serve_forever()
