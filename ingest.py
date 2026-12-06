"""Man United news ingestion: fetch RSS feeds, normalize, dedupe, write data/news.json."""
import calendar
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests

ROOT = Path(__file__).parent
SOURCES_FILE = ROOT / "sources.json"
OUTPUT_FILE = ROOT / "site" / "data" / "news.json"
STATUS_FILE = ROOT / "site" / "data" / "status.json"
MAX_ARTICLES = 500
MAX_AGE_DAYS = 30
TIMEOUT = 15
RETRIES = 3
UA = "Mozilla/5.0 (compatible; ManUnitedNewsTracker/0.1)"

# Used for sources that mix several clubs (filter: true).
RELEVANCE = re.compile(
    r"man(?:chester)?\.? ?utd|man(?:chester)? united|old trafford|carrington|"
    r"red devils|amorim|ten hag|ineos|ratcliffe|carrick|pochettino|manchester clubs", re.I)

# Feeds that tag every item "Manchester United" (even league roundups) list the primary tag first.
CLUB_TAG = "manchester united"

HEALTH_FILE = ROOT / "site" / "data" / "health.json"
HEALTH_DAYS = 7

# Slug patterns: MEN ".../x-live-34906479", Guardian ".../live/2026/..." or "...-live", Sky "...-live-updates-...".
LIVE_PATH = re.compile(
    r"(?:^|/)live(?:/|$)|-live-\d+$|-live$|news-live-|live-updates|live-blog|live-reaction|as-it-happened", re.I)
POLL_PATH = re.compile(r"(?:^|[/-])poll(?:[-/]|$)|/quiz", re.I)


def classify(article: dict) -> str:
    """news | live | poll | video | gallery, from URL slug and title."""
    path = urlsplit(article["url"]).path.lower()
    title = article["title"]
    if "/videos/" in path or "/video/" in path:
        return "video"
    if "/gallery/" in path or re.search(r"\bin pictures\b", title, re.I):
        return "gallery"
    if POLL_PATH.search(path) or re.match(r"\s*(poll|quiz)\s*:", title, re.I):
        return "poll"
    if (LIVE_PATH.search(path) or re.search(r"\bLIVE\b", title)  # uppercase LIVE only
            or re.search(r"[–-]\s*live$", title, re.I) or "as it happened" in title.lower()):
        return "live"
    return "news"


TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
                   "utm_content", "at_medium", "at_campaign", "ocid", "cmpid"}

log = logging.getLogger("ingest")


def normalize_url(url: str) -> str:
    """Canonical form used for dedupe: lowercase host, no tracking params/fragment."""
    p = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if k not in TRACKING_PARAMS])
    path = p.path.rstrip("/") or "/"
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, query, ""))


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def clean_text(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"&nbsp;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            return datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc)
    return None


def entry_image(entry) -> str | None:
    for key in ("media_thumbnail", "media_content"):
        items = entry.get(key) or []
        if items and items[0].get("url"):
            return items[0]["url"]
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image") and enc.get("href"):
            return enc["href"]
    return None


def is_relevant(entry, source: dict, title: str, summary: str, link: str) -> bool:
    """source["filter"]: false/"none" keep all; true/"keywords" need a United keyword;
    "tags" keep if a keyword matches OR the entry's first tag is Manchester United."""
    mode = source.get("filter", False)
    if mode in (False, None, "none"):
        return True
    if RELEVANCE.search(f"{title} {summary} {link}"):
        return True
    if mode == "tags":
        tags = entry.get("tags") or []
        return bool(tags) and tags[0].get("term", "").lower() == CLUB_TAG
    return False


def parse_feed(content: bytes, source: dict) -> list[dict]:
    """Turn raw feed bytes into article dicts. Pure function: easy to test."""
    feed = feedparser.parse(content)
    articles = []
    for e in feed.entries:
        title = clean_text(e.get("title", ""))
        link = e.get("link", "")
        when = entry_time(e)
        if not title or not link or not when:
            continue  # unusable entry
        summary = clean_text(e.get("summary", ""))[:400]
        if not is_relevant(e, source, title, summary, link):
            continue
        articles.append({
            "title": title,
            "url": link,
            "source": source["name"],
            "published": when.isoformat(),
            "summary": summary,
            "image": entry_image(e),
        })
    return articles


# ---- Guardian Open Platform API -------------------------------------------------------------
# The Guardian blocks its RSS feed for requests from GitHub's servers (403), so in the automation we use
# its official API instead. Free developer key: non-commercial, 1 call/sec, 500 calls/day (we use ~125).
GUARDIAN_API = "https://content.guardianapis.com/search"


def parse_guardian(data: dict, source: dict) -> list[dict]:
    """Turn a Guardian API search response into article dicts (same shape as parse_feed)."""
    articles = []
    for r in (data.get("response") or {}).get("results") or []:
        title = clean_text(r.get("webTitle", ""))
        link = r.get("webUrl", "")
        published = r.get("webPublicationDate", "")
        if not title or not link or not published:
            continue
        fields = r.get("fields") or {}
        summary = clean_text(fields.get("trailText", ""))[:400]
        # Present keyword tags like RSS categories so the same "tags" relevance rule applies.
        entry = {"tags": [{"term": t.get("webTitle", "")} for t in r.get("tags") or [] if t.get("type") == "keyword"]}
        if not is_relevant(entry, source, title, summary, link):
            continue
        when = datetime.fromisoformat(published.replace("Z", "+00:00")).astimezone(timezone.utc)
        articles.append({
            "title": title,
            "url": link,
            "source": source["name"],
            "published": when.isoformat(),
            "summary": summary,
            "image": fields.get("thumbnail"),
        })
    return articles


def fetch_guardian(source: dict, key: str) -> list[dict]:
    params = {"tag": source.get("api_tag", "football/manchester-united"), "order-by": "newest",
              "page-size": 30, "show-fields": "trailText,thumbnail", "show-tags": "keyword", "api-key": key}
    last_status = None
    for attempt in range(1, RETRIES + 1):
        try:
            r = requests.get(GUARDIAN_API, params=params, headers={"User-Agent": UA}, timeout=TIMEOUT)
            last_status = r.status_code
            if r.ok:
                return parse_guardian(r.json(), source)
        except (requests.RequestException, ValueError) as exc:
            last_status = type(exc).__name__  # never log the URL: it contains the key
        log.warning("Guardian API attempt %d failed: %s", attempt, last_status)
        time.sleep(2 * attempt)
    raise RuntimeError(f"Guardian API failed: {last_status}")


def fetch_source(source: dict) -> list[dict]:
    """Use the Guardian API when configured and a key is available; otherwise the RSS feed."""
    if source.get("type") == "guardian_api":
        key = os.environ.get("GUARDIAN_API_KEY", "").strip()
        if key:
            return fetch_guardian(source, key)
        log.info("%s: no GUARDIAN_API_KEY set, using RSS feed instead", source["name"])
    return parse_feed(fetch(source["url"]), source)


def dedupe(articles: list[dict]) -> list[dict]:
    """Drop repeats by normalized URL or normalized title; keep the earliest-seen."""
    seen_urls, seen_titles, out = set(), set(), []
    for a in sorted(articles, key=lambda a: a["published"], reverse=True):
        u, t = normalize_url(a["url"]), normalize_title(a["title"])
        if u in seen_urls or t in seen_titles:
            continue
        seen_urls.add(u)
        seen_titles.add(t)
        out.append(a)
    return out


def fetch(url: str) -> bytes:
    last = None
    for attempt in range(1, RETRIES + 1):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
            return r.content
        except requests.RequestException as exc:
            last = exc
            log.warning("fetch %s attempt %d failed: %s", url, attempt, exc)
            time.sleep(2 * attempt)
    raise last


def load_existing() -> list[dict]:
    try:
        return json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))["articles"]
    except (FileNotFoundError, KeyError, json.JSONDecodeError):
        return []


def record_health(now: str, new_count: int, status: list[dict]) -> None:
    """Append this run to health.json and keep only the last HEALTH_DAYS days."""
    try:
        runs = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))["runs"]
    except (FileNotFoundError, KeyError, json.JSONDecodeError):
        runs = []
    runs.append({"t": now, "new": new_count,
                 "s": {s["source"]: [1 if s["ok"] else 0, s.get("items", 0)] for s in status}})
    cutoff = datetime.now(timezone.utc).timestamp() - HEALTH_DAYS * 86400
    runs = [r for r in runs if datetime.fromisoformat(r["t"]).timestamp() >= cutoff]
    HEALTH_FILE.write_text(json.dumps({"runs": runs}, separators=(",", ":")), encoding="utf-8")


def run() -> int:
    sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    existing = load_existing()
    fetched, status = [], []
    for src in sources:
        try:
            items = fetch_source(src)
            fetched.extend(items)
            status.append({"source": src["name"], "ok": True, "items": len(items)})
            log.info("%s: %d items", src["name"], len(items))
        except Exception as exc:  # one bad source must not stop the others
            status.append({"source": src["name"], "ok": False, "error": str(exc)})
            log.error("%s FAILED: %s", src["name"], exc)

    # Merge with previous run so articles that rolled out of a feed are kept.
    merged = dedupe(fetched + existing)
    cutoff = datetime.now(timezone.utc).timestamp() - MAX_AGE_DAYS * 86400
    merged = [a for a in merged if datetime.fromisoformat(a["published"]).timestamp() >= cutoff]
    merged = merged[:MAX_ARTICLES]
    for a in merged:  # also re-labels articles stored before classification existed
        a["kind"] = classify(a)
    new_count = len(merged) - len({normalize_url(a["url"]) for a in existing} & {normalize_url(a["url"]) for a in merged})

    now = datetime.now(timezone.utc).isoformat()
    OUTPUT_FILE.parent.mkdir(exist_ok=True)
    if not any(s["ok"] for s in status):
        log.error("All sources failed; leaving news.json untouched")
    else:
        OUTPUT_FILE.write_text(json.dumps({"updated": now, "articles": merged},
                                          ensure_ascii=False, indent=1), encoding="utf-8")
    STATUS_FILE.write_text(json.dumps({"run": now, "new": new_count, "sources": status},
                                      indent=1), encoding="utf-8")
    record_health(now, new_count, status)
    log.info("Done: %d articles total, %d new", len(merged), new_count)
    return 0 if any(s["ok"] for s in status) else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(run())
