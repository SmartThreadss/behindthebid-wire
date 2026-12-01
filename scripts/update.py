#!/usr/bin/env python3
"""Behind the Bid Wire — collects live-commerce news, has Claude write a
seller-focused summary of each new story, and rebuilds the static site.

Standard library only. Runs every 10 minutes from GitHub Actions.
Needs the ANTHROPIC_API_KEY secret. Without it, stories are listed with
their original headline and no summary.
"""
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "items.json")
SITE = os.path.join(ROOT, "site")

MODEL = os.environ.get("BTB_MODEL", "claude-haiku-5-5")
MAX_NEW_PER_RUN = 20          # cap AI calls per run
KEEP_DAYS = 14                # items older than this drop off the site
MAX_AGE_HOURS = 72            # ignore feed entries older than this

GOOGLE_NEWS_QUERIES = [
    # Whatnot
    "Whatnot live shopping", "Whatnot sellers", "Whatnot app",
    # TikTok
    "TikTok Shop LIVE", "TikTok Shop sellers", "TikTok Shop affiliate",
    # eBay / Amazon / Instagram / YouTube
    "eBay Live", "Amazon Live shopping", "Instagram shopping affiliate",
    "Instagram Live shopping", "YouTube Shopping live",
    # Other live platforms
    "Poshmark live", "Depop live", "Mercari live", "TalkShopLive",
    "CommentSold", "Popshop Live", "NTWRK app", "StockX Live",
    "Fanatics Live", "Fanatics Collect", "Shopify live shopping",
    "QVC streaming", "Shopee Live", "Lazada live",
    # The whole category
    "livestream shopping", "live commerce", "live selling",
    "social commerce", "shoppable video", "creator commerce",
    "live auction app", "resale live selling",
]

DIRECT_FEEDS = [
    ("Value Added Resource", "https://www.valueaddedresource.net/rss/"),
    ("Whatnot blog", "https://blog.teamwhatnot.com/unitedstates?format=rss"),
    ("Modern Retail", "https://www.modernretail.co/feed/"),
    ("Retail Dive", "https://www.retaildive.com/feeds/news/"),
    ("ChannelX", "https://channelx.world/feed/"),
    ("TechCrunch Commerce", "https://techcrunch.com/category/commerce/feed/"),
    ("Tubefilter", "https://www.tubefilter.com/feed/"),
    ("eBay Inc.", "https://www.ebayinc.com/stories/news/feed/"),
    ("Reddit r/whatnotapp", "https://www.reddit.com/r/whatnotapp/new/.rss"),
    ("Reddit r/TikTokShop", "https://www.reddit.com/r/TikTokShop/new/.rss"),
    ("Reddit r/Flipping", "https://www.reddit.com/r/Flipping/new/.rss"),
]

# Direct feeds cover lots of topics, so only items mentioning one of these go to the AI.
KEYWORDS = [
    "live", "livestream", "whatnot", "tiktok shop", "ebay", "auction", "seller",
    "social commerce", "shoppable", "creator", "affiliate", "poshmark", "depop",
    "mercari", "stockx", "fanatics", "qvc", "shopee", "lazada", "talkshop",
    "commentsold", "popshop", "ntwrk", "resale", "marketplace",
]

UA = "Mozilla/5.0 (compatible; BehindTheBidWire/1.0; +https://github.com)"


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_tags(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_date(s):
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def parse_feed(raw, source_name):
    out = []
    root = ET.fromstring(raw)
    atom = "{http://www.w3.org/2005/Atom}"
    for it in root.iter("item"):
        title = strip_tags(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        desc = strip_tags(it.findtext("description"))
        pub = parse_date(it.findtext("pubDate"))
        src_el = it.find("source")
        src = strip_tags(src_el.text) if src_el is not None and src_el.text else source_name
        out.append({"title": title, "link": link, "desc": desc, "published": pub, "source": src})
    for it in root.iter(atom + "entry"):
        title = strip_tags(it.findtext(atom + "title"))
        link_el = it.find(atom + "link")
        link = link_el.get("href") if link_el is not None else ""
        desc = strip_tags(it.findtext(atom + "summary") or it.findtext(atom + "content"))
        pub = parse_date(it.findtext(atom + "updated") or it.findtext(atom + "published"))
        out.append({"title": title, "link": link, "desc": desc, "published": pub, "source": source_name})
    return out


def collect():
    entries = []
    for q in GOOGLE_NEWS_QUERIES:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": q + " when:2d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            entries += parse_feed(fetch(url), "Google News")
        except Exception as e:
            print(f"[warn] {q}: {e}", file=sys.stderr)
    for name, url in DIRECT_FEEDS:
        try:
            for e in parse_feed(fetch(url), name):
                text = (e["title"] + " " + e["desc"]).lower()
                if any(k in text for k in KEYWORDS):
                    entries.append(e)
        except Exception as e:
            print(f"[warn] {name}: {e}", file=sys.stderr)
    return entries


def norm_title(t):
    t = re.sub(r"\s+-\s+[^-]+$", "", t)  # Google News appends " - Publisher"
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


def key_for(e):
    return hashlib.sha1(norm_title(e["title"]).encode()).hexdigest()[:16]


SYSTEM = """You edit Behind the Bid, a news feed for people who sell on live-shopping
platforms (Whatnot, TikTok Shop, eBay Live, Instagram, Amazon Live, Shopee and others).

You get one news item: a headline, a short description and the publisher.
Use ONLY that text. Never add numbers, dates, names or claims that are not in it.
If the text is too thin to say anything specific, keep the summary general.

Return JSON only, no other text:
{"relevant": true|false,
 "headline": "<= 90 chars, plain, factual, no clickbait, no emoji",
 "why": "1-2 sentences, <= 240 chars: what happened and why it matters to a live seller",
 "category": one of ["Platform change","Fees & money","Big sale","Launch","Funding & deals","Trend","Event"],
 "score": 1-10 (how much a live seller needs to know this)}

relevant=false for: items not about live/social commerce, ads, stock-price chatter,
recaps of very old news, and duplicates of a generic shopping story."""


def ask_claude(e):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"relevant": True, "headline": e["title"][:120], "why": "",
                "category": "News", "score": 5}
    user = f"Headline: {e['title']}\nPublisher: {e['source']}\nDescription: {e['desc'][:1200]}"
    body = json.dumps({"model": MODEL, "max_tokens": 400, "system": SYSTEM,
                       "messages": [{"role": "user", "content": user}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read())
    text = "".join(b.get("text", "") for b in resp.get("content", []))
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else {"relevant": False}


def load():
    try:
        with open(DATA) as f:
            return json.load(f)
    except Exception:
        return []


def save(items):
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, "w") as f:
        json.dump(items, f, indent=1, ensure_ascii=False)


def update():
    items = load()
    seen = {i["id"] for i in items}
    now = datetime.now(timezone.utc)
    fresh = []
    for e in collect():
        if not e["title"] or not e["link"].startswith("https://"):
            continue
        if e["published"] and now - e["published"] > timedelta(hours=MAX_AGE_HOURS):
            continue
        k = key_for(e)
        if k in seen:
            continue
        seen.add(k)
        fresh.append((k, e))
    fresh.sort(key=lambda x: x[1]["published"] or now, reverse=True)
    added = 0
    for k, e in fresh[:MAX_NEW_PER_RUN]:
        try:
            r = ask_claude(e)
        except Exception as ex:
            print(f"[warn] AI: {ex}", file=sys.stderr)
            seen.discard(k)
            continue
        if not r.get("relevant"):
            items.append({"id": k, "hidden": True, "added": now.isoformat()})
            continue
        items.append({
            "id": k,
            "headline": str(r.get("headline") or e["title"])[:140],
            "why": str(r.get("why") or "")[:300],
            "category": str(r.get("category") or "News")[:30],
            "score": int(r.get("score") or 5),
            "source": e["source"][:60],
            "link": e["link"],
            "published": (e["published"] or now).isoformat(),
            "added": now.isoformat(),
        })
        added += 1
        time.sleep(0.5)
    cutoff = now - timedelta(days=KEEP_DAYS)
    items = [i for i in items if datetime.fromisoformat(i["added"]) > cutoff]
    save(items)
    print(f"added {added} stories, {len(items)} kept")
    return items


# ---------- site ----------

def esc(s):
    return html.escape(str(s), quote=True)


def ago(iso, now):
    d = now - datetime.fromisoformat(iso)
    m = int(d.total_seconds() // 60)
    if m < 60:
        return f"{max(m,1)}m ago"
    if m < 1440:
        return f"{m//60}h ago"
    return f"{m//1440}d ago"


CSS = """
*{box-sizing:border-box}body{margin:0;background:#0B0B0B;color:#fff;font-family:Inter,system-ui,-apple-system,Segoe UI,sans-serif}
a{color:inherit;text-decoration:none}.wrap{max-width:760px;margin:0 auto;padding:28px 20px 64px}
header{display:flex;align-items:center;gap:14px;padding-bottom:22px;border-bottom:1px solid #2a2a2a}
.logo{width:44px;height:44px;border-radius:22px;background:#D4A84A;color:#0B0B0B;font-weight:800;font-size:24px;display:flex;align-items:center;justify-content:center}
.brand{font-weight:800;letter-spacing:3px;font-size:18px}.tag{color:#BDBDBD;font-size:14px;margin-top:2px}
.live{margin-left:auto;font-size:13px;color:#D4A84A;font-weight:600;white-space:nowrap}
h2{font-size:13px;letter-spacing:2px;color:#D4A84A;margin:30px 0 12px}
.top{display:grid;gap:12px}.card{display:block;border:1px solid #2a2a2a;border-radius:12px;padding:18px}
.card:hover{border-color:#D4A84A}.top .card{border-color:#5a4a22;background:#141109}
.meta{font-size:12px;color:#9a9a9a;display:flex;gap:8px;flex-wrap:wrap}.cat{color:#D4A84A;font-weight:600}
.hl{font-size:19px;font-weight:700;line-height:1.3;margin:6px 0}.why{font-size:15px;line-height:1.5;color:#d8d8d8}
.list{display:grid;gap:10px}footer{margin-top:40px;font-size:13px;color:#8a8a8a;line-height:1.6}
footer a{color:#D4A84A}
"""


def card(i, now):
    why = f'<div class="why">{esc(i["why"])}</div>' if i.get("why") else ""
    return (f'<a class="card" href="{esc(i["link"])}" target="_blank" rel="noopener nofollow">'
            f'<div class="meta"><span class="cat">{esc(i["category"])}</span>'
            f'<span>{esc(i["source"])}</span><span>{ago(i["published"], now)}</span></div>'
            f'<div class="hl">{esc(i["headline"])}</div>{why}</a>')


GENERIC = {"tiktok", "shop", "shopping", "live", "livestream", "commerce", "social",
           "seller", "sellers", "creator", "creators", "with", "from", "into", "over",
           "after", "this", "that", "their", "will", "more", "about", "platform", "news"}


def sig(headline):
    return {w for w in re.findall(r"[a-z0-9]+", headline.lower())
            if len(w) > 3 and w not in GENERIC}


def dedupe(items):
    """Show one card per story when several outlets cover the same news."""
    kept, sigs = [], []
    for i in sorted(items, key=lambda i: (-i["score"], i["published"])):
        s = sig(i["headline"])
        dup = any(len(s & t) >= 3 and len(s & t) / min(len(s), len(t)) >= 0.5
                  for t in sigs if s and t)
        if not dup:
            kept.append(i)
            sigs.append(s)
    return kept


def build(items):
    now = datetime.now(timezone.utc)
    vis = dedupe([i for i in items if not i.get("hidden")])
    vis.sort(key=lambda i: i["published"], reverse=True)
    day_ago = now - timedelta(hours=24)
    top = sorted([i for i in vis if datetime.fromisoformat(i["published"]) > day_ago],
                 key=lambda i: (-i["score"], i["published"]))[:3]
    top_ids = {i["id"] for i in top}
    rest = [i for i in vis if i["id"] not in top_ids][:80]
    updated = now.astimezone(ZoneInfo("America/Chicago")).strftime("%b %-d, %-I:%M %p CT")
    top_html = "".join(card(i, now) for i in top) or '<div class="why">Checking the wire…</div>'
    rest_html = "".join(card(i, now) for i in rest)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="600">
<title>Behind the Bid Wire — live commerce news for sellers</title>
<meta name="description" content="Live commerce news for sellers, updated every 10 minutes: Whatnot, TikTok Shop, eBay Live, Instagram, YouTube, Poshmark and more.">
<style>{CSS}</style></head><body><div class="wrap">
<header><div class="logo">B</div><div><div class="brand">BEHIND THE BID</div>
<div class="tag">Live commerce news for sellers</div></div><div class="live">● Updated {esc(updated)}</div></header>
<h2>TOP STORIES · LAST 24 HOURS</h2><div class="top">{top_html}</div>
<h2>THE WIRE</h2><div class="list">{rest_html}</div>
<footer>Summaries are written by AI from each publisher's headline and description. Tap a story to read the original.<br>
Daily briefing on Instagram: <a href="https://www.instagram.com/behindthebiddaily/">@behindthebiddaily</a></footer>
</div></body></html>"""
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "index.html"), "w") as f:
        f.write(page)
    with open(os.path.join(SITE, "top.json"), "w") as f:
        json.dump(top, f, indent=1, ensure_ascii=False)


if __name__ == "__main__":
    if "--build-only" in sys.argv:
        build(load())
    else:
        build(update())
