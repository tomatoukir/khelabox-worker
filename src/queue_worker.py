#!/usr/bin/env python3
"""ShopWorker worker translation queue: pull untranslated titles from the
site (via SSH reverse tunnel), translate with Argos
(zh->en, en->bn), post quality-gated results back. STATELESS: the queue and all results live on the main
server; this script stores nothing, so a dead worker only pauses the
background queue (customer titles use interim/dictionary text)."""
import json, os, re, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    CFG = json.load(open(os.environ.get("WORKER_CONFIG", "/etc/shop-worker/config.json")))
except Exception:
    CFG = {}
TOKEN = os.environ.get("WORKER_TOKEN") or CFG.get("token", "")
SITE = os.environ.get("MAIN_SITE_URL", "http://127.0.0.1:3001")
LIBRE = os.environ.get("TRANSLATE_URL", "http://127.0.0.1:5003")  # LibreTranslate wrapper (TRANSLATION_ENGINE=libre default; set 5002 for Argos), LibreTranslate-shaped API
CJK = re.compile(r"[\u3400-\u9fff]")

def call(url, data=None, timeout=30):
    headers = {"Content-Type": "application/json", "X-Worker-Token": TOKEN}
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def libre(texts, src, tgt):
    if not texts: return []
    # Translate service requires the worker token when one is set;
    # without this header every queue batch got HTTP 401.
    req = urllib.request.Request(LIBRE + "/translate",
        data=json.dumps({"q": texts, "source": src, "target": tgt, "format": "text"}).encode(),
        headers={"Content-Type": "application/json", "X-Worker-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.load(r)["translatedText"]
    return out if isinstance(out, list) else [out]

NOUN_EXPECT = [
    ("连体衣", ("romper","onesie","bodysuit","jumpsuit")), ("哈衣", ("romper","onesie","bodysuit")),
    ("套装", ("set","suit")), ("睡衣", ("pajama","pyjama","sleepwear")), ("毛绒", ("plush","stuffed")),
    ("积木", ("block","magnetic")), ("磁力", ("magnetic",)), ("遥控", ("remote",)),
    ("奶瓶", ("bottle",)), ("拼图", ("puzzle",)), ("鞋", ("shoe","sneaker","sandal")),
    ("裙", ("dress","skirt")), ("泡泡", ("bubble",)), ("娃娃", ("doll",)), ("公仔", ("doll","figure","plush")),
    ("推车", ("stroller",)), ("纸尿裤", ("diaper",)), ("帽", ("hat","cap")), ("袜", ("sock",)),
    ("裤", ("pant","trouser","short")), ("外套", ("jacket","coat")), ("书包", ("bag","backpack")),
    ("玩具车", ("car",)), ("挖掘机", ("excavator",)), ("风筝", ("kite",)), ("帐篷", ("tent",)),
]

SPAM=[r"\b(wholesale|dropshipping|drop shipping|factory direct|direct factory|source factory|super factory|manufacturer direct|factory price|wholesale price|free shipping|hot sale|hot selling|best selling|new arrival|cross[- ]border|one piece delivery|in stock|ready stock|oem|odm)\b",
 r"\b(box gauge|carton gauge|box rules?)\b[^,\u00b7]*",
 r"\b(old national goods|national goods|classic national|domestic products?)\b"]
CORRECTIONS=[(r"\bplum milk\b","Yongmei Milk Lotion","\u8be0\u6885"),
 (r"\bmaple milk\b","Yongmei Milk Lotion","\u8be0\u6885"),
 (r"\blemon milk\b","Lemon Honey Lotion","\u67e0\u6aac\u871c"),
 (r"\bmilk liquid\b","Milk Lotion","\u5976\u6db2"),
 (r"\bbody cream\b","Body Lotion","\u8eab\u4f53\u4e73"),
 (r"\bbody milk\b","Body Lotion","\u8eab\u4f53\u4e73"),
 (r"\bskin care products?\b","Skincare","\u62a4\u80a4"),
 (r"\bwetting after bath\b","After-Bath Moisturizing","\u6d74\u540e\u4e73"),
 (r"\bold[- ]fashioned\b","Classic","\u8001")]
KEEP_CAPS={"usb","led","rc","abs","eva","pvc","pp","pe","3d","gps","wifi","uv","spf"}
def title_case(t):
    def rep(m):
        w=m.group(0); low=w.lower()
        if low in KEEP_CAPS: return low.upper()
        if re.match(r"^[A-Z][a-z]+$",w): return w
        if re.match(r"^[A-Z]{2,3}$",w): return w
        return low.capitalize()
    t=re.sub(r"[A-Za-z][A-Za-z'\-]*",rep,t)
    return re.sub(r"\b(And|Or|For|With|Of|The|To|A|An)\b",
        lambda m: m.group(0) if m.start()==0 else m.group(0).lower(),t)
def clean_title(raw,src=""):
    t=CJK.sub(" ",raw or "").strip()
    for pat,rep,zh in CORRECTIONS:
        if not zh or zh in src: t=re.sub(pat,rep,t,flags=re.I)
    for pat in SPAM: t=re.sub(pat," ",t,flags=re.I)
    t=re.sub(r"(\d+(?:\.\d+)?)\s*(G|KG|ML|L|CM|MM)\b",lambda m:m.group(1)+m.group(2).lower(),t)
    t=re.sub(r"\b([\w'\-]+(?:\s+[\w'\-]+){1,2})\s+\1\b",r"\1",t,flags=re.I)
    t=re.sub(r"\b([A-Za-z]{3,})\s+\1\b",r"\1",t,flags=re.I)
    t=re.sub(r"\s*[-\u2013\u2014]\s*\d{2,}\s*$","",t)
    t=re.sub(r"\s+"," ",t).strip(" ,;\u00b7|/\\-")
    return title_case(t)[:160].strip()
def prepare_src(t):
    t=re.sub(r"\u7bb1\u89c4\s*\d+"," ",t or "")
    for zh in ["\u4e00\u4ef6\u4ee3\u53d1","\u5382\u5bb6\u76f4\u9500","\u6e90\u5934\u5de5\u5382","\u8de8\u5883","\u6279\u53d1","\u62db\u4ee3\u7406","\u73b0\u8d27","\u5305\u90ae","\u70ed\u5356","\u7206\u6b3e"]:
        t=t.replace(zh," ")
    return re.sub(r"\s+"," ",t.replace("\u8be0\u6885"," Yongmei ")).strip()

GARBLE = ("thong","undergarment","knapsack","wisdom","out-of-house","land cruiser","in net","mimeer","♪","tweezed","tweed","embroidery bowl","wetting","emulsion","lactation","mill place","longmei","maple milk","wholesaler","soaked in","four-roader","unending summer","plum milk","skincare product","everyday product","national goods","box gauge")
def bad_en(t, title_cn=""):
    if GENERIC_EN.search((t or "").strip()):
        return True
    low = (t or "").lower()
    if any(g in low for g in GARBLE): return True
    for zh, words in NOUN_EXPECT:
        if zh in title_cn and not any(w in low for w in words):
            return True
    return _bad_en_basic(t)

def _bad_en_basic(t):
    t = (t or "").strip()
    if not t or CJK.search(t): return True
    if len(re.findall(r"[A-Za-z]{3,}", t)) < 2: return True
    if re.search(r"\b(fire|wholesale)\s*!", t, re.I): return True
    if re.search(r"\s(Fire|Load)$", t): return True
    if re.search(r"\b(\w{3,})\s+\1\s+\1\b", t, re.I): return True
    return False

GENERIC_EN = re.compile(r"^(everyday|daily|general|skincare|skin care|beauty|cosmetics?|personal care|toy|baby clothing|baby clothes|baby item|baby items|plush toy|educational toy|outdoor toy|kids everyday|kids daily|flower|flowers|plant|green plant|potted plant|potted flower)\s+(product|products|item|items|essential|essentials|plant|flower)(\s|\u00b7|$)|^(potted plant|potted flower plant|flowers? item|green plant|plant item|flower plant|plant seeds?|kids everyday essential|everyday essential|daily essential|baby care essential|product|item|toy|plant|flower|flowers|seeds?)$", re.I)
BN_SPECIES = [(r"bougainvillea", "\u09ac\u09be\u0997\u09be\u09a8\u09ac\u09bf\u09b2\u09be\u09b8"), (r"hydrangea", "\u09b9\u09be\u0987\u09a1\u09cd\u09b0\u09c7\u099e\u09cd\u099c\u09be"), (r"sedum", "\u09b8\u09c7\u09a1\u09be\u09ae"), (r"allium", "\u0985\u09cd\u09af\u09be\u09b2\u09bf\u09af\u09bc\u09be\u09ae"), (r"mint", "\u09aa\u09c1\u09a6\u09bf\u09a8\u09be"), (r"lavender", "\u09b2\u09cd\u09af\u09be\u09ad\u09c7\u09a8\u09cd\u09a1\u09be\u09b0"), (r"sunflower", "\u09b8\u09c2\u09b0\u09cd\u09af\u09ae\u09c1\u0996\u09c0"), (r"tulip", "\u099f\u09bf\u0989\u09b2\u09bf\u09aa"), (r"rose", "\u0997\u09cb\u09b2\u09be\u09aa"), (r"orchid", "\u0985\u09b0\u09cd\u0995\u09bf\u09a1"), (r"ointment|anti-itch", "\u09ae\u09b2\u09ae")]
def bad_bn(t, en_src=""):
    t = t or ""
    if len(re.findall(r"[\u0980-\u09FF]{2,}", t)) < 2:
        return True
    if re.search(r"[A-Za-z]{3,}", t):
        return True
    for pat, bn in BN_SPECIES:
        if re.search(pat, en_src or "", re.I) and bn not in t:
            return True
    return False

def main():
    t0 = time.time()
    try:
        items = call(SITE + "/api/worker/queue").get("items", [])
    except Exception as e:
        # One clean line, exit 0: the timer retries in 3 minutes.
        # (MAIN_SITE_URL must be the SSH tunnel http://127.0.0.1:3001;
        # the public https URL is bot-blocked for Python clients,
        # HTTP 403, which made this unit fail every run.)
        print(f"queue pull failed: {type(e).__name__} "
              f"{getattr(e, 'code', '')} site={SITE}")
        return
    if not items:
        print("queue empty"); return
    results = []
    en_of = {}
    need_en = [i for i in items if i.get("needEn")]
    chunks = [need_en[s:s+20] for s in range(0, len(need_en), 20)]
    def en_chunk(chunk):
        try: return libre([prepare_src(i["titleCn"][:160]) for i in chunk], "zh-Hans", "en")
        except Exception as e: print("libre en failed", type(e).__name__); return [""] * len(chunk)
    # 2 chunk workers: the translate gate is the real limiter, and
    # the worker may have only 2 cores (4 workers just oversubscribe).
    with ThreadPoolExecutor(max_workers=2) as ex:
        chunk_outs = list(ex.map(en_chunk, chunks))
    for chunk, out in zip(chunks, chunk_outs):
        for i, t in zip(chunk, out):
            t = clean_title(t or "", i["titleCn"])
            en_of[i["offerId"]] = "" if bad_en(t, i["titleCn"]) else t[:200]
    need_bn = [i for i in items if i.get("needBn")]
    bn_of = {}
    srcs = [(i, en_of.get(i["offerId"]) or i.get("titleEn") or "") for i in need_bn]
    srcs = [(i, t) for i, t in srcs if t and not bad_en(t)]
    for s in range(0, len(srcs), 20):
        chunk = srcs[s:s+20]
        try:
            out = libre([t[:160] for _, t in chunk], "en", "bn")
        except Exception as e:
            print("libre bn failed", type(e).__name__); out = [""] * len(chunk)
        for (i, _), t in zip(chunk, out):
            t = CJK.sub(" ", t or "").strip()
            bn_of[i["offerId"]] = "" if bad_bn(t, en_of.get(i["offerId"]) or i.get("titleEn") or "") else t[:200]
    for i in items:
        r = {"offerId": i["offerId"], "titleCn": i["titleCn"]}
        if en_of.get(i["offerId"]): r["en"] = en_of[i["offerId"]]
        if bn_of.get(i["offerId"]): r["bn"] = bn_of[i["offerId"]]
        if "en" in r or "bn" in r: results.append(r)
    try:
        applied = call(SITE + "/api/worker/queue", {"results": results}).get("applied", 0) if results else 0
    except Exception as e:
        print(f"queue post-back failed: {type(e).__name__} "
              f"{getattr(e, 'code', '')} results={len(results)}")
        return
    print(f"items={len(items)} en={sum(1 for v in en_of.values() if v)} bn={sum(1 for v in bn_of.values() if v)} applied={applied} {time.time()-t0:.1f}s")

if __name__ == "__main__":
    main()
