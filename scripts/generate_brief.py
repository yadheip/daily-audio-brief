import datetime
import email.utils
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
from google import genai

RSS_FEEDS = [
    "https://feeds.npr.org/1001/rss.xml",
    "https://www.theverge.com/rss/index.xml",
    "https://feeds.npr.org/500005/podcast.xml",
    "https://unbiasedheadlines.com/podcasts.rss",
    "https://feed.podbean.com/dailyworldbrief/feed.xml",
]

PODCAST_TRANSCRIPT_FEEDS = {
    "https://feeds.npr.org/500005/podcast.xml",
    "https://unbiasedheadlines.com/podcasts.rss",
    "https://feed.podbean.com/dailyworldbrief/feed.xml",
}

NPR_NEWS_NOW_URL = "https://feeds.npr.org/500005/podcast.xml"

MAX_TRANSCRIPTS_PER_FEED = {
    NPR_NEWS_NOW_URL: 24,
    "https://unbiasedheadlines.com/podcasts.rss": 12,
    "https://feed.podbean.com/dailyworldbrief/feed.xml": 12,
}

INCLUDE_KEYWORDS = []
EXCLUDE_KEYWORDS = ["sponsored"]

MAX_ITEMS_PER_FEED = 12
MAX_AGE_HOURS = 24
KEEP_DAYS = 2
MAX_TRANSCRIPT_CHARS = 5000
VOICES = [
    "en-US-AndrewNeural",
    "en-US-ChristopherNeural",
    "en-US-AriaNeural",
]

PODCAST_NS = "https://podcastindex.org/namespace/1.0"
TRANSCRIPT_MIME_TYPES = (
    "text/plain",
    "text/vtt",
    "application/x-subrip",
    "application/srt",
    "text/html",
)

ROOT = Path(__file__).resolve().parent.parent
EPISODES_DIR = ROOT / "episodes"
FEED_DIR = ROOT / "feed"
CACHE_DIR = ROOT / ".cache"
TRANSCRIPTS_DIR = CACHE_DIR / "transcripts"
SCRIPTS_DIR = CACHE_DIR / "scripts"
MANIFEST_PATH = CACHE_DIR / "manifest.json"

PAGES_BASE_URL = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
FEED_TOKEN = os.environ.get("FEED_TOKEN", "").strip()
FEED_FILENAME = f"podcast-{FEED_TOKEN}.xml" if FEED_TOKEN else "podcast.xml"
FEED_PATH = FEED_DIR / FEED_FILENAME

TRANSCRIBE_MODEL = os.environ.get("GEMINI_TRANSCRIBE_MODEL", "gemini-3.5-flash-lite")
SUMMARY_MODEL = os.environ.get("GEMINI_SUMMARY_MODEL", "gemini-3.5-flash-lite")
ALLOW_AUDIO_FALLBACK = os.environ.get("ALLOW_AUDIO_FALLBACK", "true").lower() in ("1", "true", "yes")

HTTP_HEADERS = {"User-Agent": "yadheip-daily-audio-brief/1.0"}

# Patterns stripped from transcripts before slicing or ledger extraction
BOILERPLATE_PATTERNS = [
    r"(?is)this message comes from.*?(?=this is npr news now|$)",
    r"(?is)want to hear this podcast without sponsor breaks\?.*?(?:plus\.npr\.org\.?|plus\.mpr\.org\.?|$)",
    r"(?is)amazon prime members can listen to npr news now.*?(?:plus\.npr\.org\.?|plus\.mpr\.org\.?|$)",
    r"(?i)\bthis is npr news now\.?\s*(?:the latest headlines,? every hour\.?)?",
    r"(?i)\blive from npr news in washington,?\s*i['’]m\s+[a-z\s\-]+\.?",
    r"(?i)\bi['’]m\s+[a-z\s\-]+,\s*npr news(?:,|\s+in)?\s*washington\.?",
    r"(?i)\byou['’]re listening to npr news(?:\s+from washington)?\.?",
    r"(?i)\bthis is npr news(?:\s+in washington)?\.?",
    r"(?i)\bthis is npr\.?",
    r"(?i)\bit['’]s npr\.?",
]

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "were", "was", "are", "but", "not", "you", "your", "their", "they", "them",
    "been", "will", "would", "could", "should", "about", "after", "before",
    "over", "under", "into", "more", "most", "some", "such", "than", "then",
    "when", "where", "which", "while", "who", "whom", "what", "also", "just",
    "like", "many", "much", "very", "new", "year", "years", "today", "says",
    "said", "npr", "news", "reports", "report", "reporting", "washington",
    "president", "trump", "united", "states", "people", "percent", "million",
    "billion", "last", "week", "month", "first", "part", "time", "told", "out",
}


def log(msg: str) -> None:
    ts = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%H:%M:%S")
    print(f"[{ts} EST] {msg}", flush=True)


def is_recent(entry, now_dt: datetime.datetime) -> bool:
    cutoff = now_dt - datetime.timedelta(hours=MAX_AGE_HOURS)
    published = entry.get("published_parsed") or entry.get("updated_parsed")
    if not published:
        return True
    dt = datetime.datetime(*published[:6], tzinfo=datetime.timezone.utc)
    return dt >= cutoff


def matches_filters(text: str) -> bool:
    lowered = text.lower()
    if any(word.lower() in lowered for word in EXCLUDE_KEYWORDS):
        return False
    if INCLUDE_KEYWORDS and not any(word.lower() in lowered for word in INCLUDE_KEYWORDS):
        return False
    return True


def _get_enclosure_url(entry) -> str | None:
    for enc in entry.get("enclosures", []):
        href = enc.get("href") or enc.get("url")
        if href:
            return href
    for link in entry.get("links", []):
        if link.get("rel") == "enclosure" and link.get("href"):
            return link["href"]
    return None


def _episode_key(feed_url: str, entry, audio_url: str | None) -> str:
    raw = (
        entry.get("id")
        or entry.get("guid")
        or audio_url
        or f"{entry.get('title', '')}|{entry.get('published', '')}"
    )
    return hashlib.sha256(f"{feed_url}::{raw}".encode("utf-8")).hexdigest()[:16]


def _fetch_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers=HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def strip_sponsor_boilerplate(text: str) -> str:
    cleaned = text
    for pattern in BOILERPLATE_PATTERNS:
        cleaned = re.sub(pattern, " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def clean_transcript_text(raw: str, mime_type: str = "") -> str:
    text = raw
    if "vtt" in mime_type or text.lstrip().startswith("WEBVTT"):
        text = re.sub(r"^WEBVTT.*?\n\n", "", text, flags=re.S)
        text = re.sub(r"(?m)^\d{2}:\d{2}(?::\d{2})?\.\d{3}\s+-->\s+.*$", "", text)
        text = re.sub(r"<[^>]+>", "", text)
    elif "srt" in mime_type or "subrip" in mime_type:
        text = re.sub(r"(?m)^\d+\s*$", "", text)
        text = re.sub(r"(?m)^\d{2}:\d{2}:\d{2},\d{3}\s+-->\s+.*$", "", text)
    elif "html" in mime_type or "<html" in text[:200].lower():
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)

    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    joined = "\n".join(lines)
    return strip_sponsor_boilerplate(joined)


def _extract_keywords(text: str) -> set[str]:
    words = re.findall(r"[A-Za-z]{4,}", text.lower())
    return {w for w in words if w not in STOPWORDS}


def extract_npr_ledger(npr_transcripts: list[str]) -> list[str]:
    """Deterministically extract and deduplicate one-line NPR News Now story entries."""
    candidate_segments: list[str] = []

    for raw_text in npr_transcripts:
        cleaned = strip_sponsor_boilerplate(raw_text)
        parts = re.split(
            r"(?:[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?,\s*NPR News(?:,\s*[A-Za-z\s]+)?\.|(?<=[.!?])\s+(?=(?:Meanwhile,|In [A-Z][a-z]+,|Officials |President |California|Russia|Ukraine|Great Britain|Emergency rooms|Mortgage rates|Wall Street|Stock|China|The National|The Federal|The Department|New restrictions|More than|A federal|A powerful|One of|At least|Imagine|2026 |Today marks|French President|EPA administrator)))",
            cleaned,
        )
        for seg in parts:
            seg = re.sub(r"\s+", " ", seg).strip()
            if len(seg) < 50:
                continue
            sentences = re.split(r"(?<=[.!?])\s+", seg)
            lead = " ".join(sentences[:2]).strip()
            if len(lead) > 220:
                lead = lead[:217].rsplit(" ", 1)[0] + "..."
            candidate_segments.append(lead)

    ledger: list[str] = []
    ledger_keywords: list[set[str]] = []

    for entry in candidate_segments:
        kws = _extract_keywords(entry)
        if len(kws) < 3:
            continue
        is_dup = False
        for existing_kws in ledger_keywords:
            overlap = len(kws & existing_kws)
            denom = max(1, min(len(kws), len(existing_kws)))
            if overlap / denom >= 0.55:
                is_dup = True
                break
        if not is_dup:
            ledger.append(entry)
            ledger_keywords.append(kws)

    log(f"NPR News Now ledger extracted: {len(ledger)} unique stories from {len(npr_transcripts)} transcripts.")
    return ledger


def _extract_feed_transcripts(feed_url: str) -> dict[str, list[tuple[str, str]]]:
    by_key: dict[str, list[tuple[str, str]]] = {}
    try:
        root = ET.fromstring(_fetch_bytes(feed_url, timeout=20))
    except Exception as exc:
        log(f"Transcript XML parse skipped for {feed_url}: {exc}")
        return by_key

    for item in root.findall(".//item"):
        guid = (item.findtext("guid") or "").strip()
        enc = item.find("enclosure")
        enc_url = (enc.attrib.get("url", "") if enc is not None else "").strip()
        keys = [k for k in (guid, enc_url) if k]
        if not keys:
            continue

        found: list[tuple[str, str]] = []
        for elem in item.iter(f"{{{PODCAST_NS}}}transcript"):
            url = (elem.attrib.get("url") or "").strip()
            mime = (elem.attrib.get("type") or "").lower().strip()
            if url:
                found.append((url, mime))
        if found:
            for
