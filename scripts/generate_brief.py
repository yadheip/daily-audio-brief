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
ENABLE_GRAMMAR_PASS = os.environ.get("ENABLE_GRAMMAR_PASS", "true").lower() in ("1", "true", "yes")

HTTP_HEADERS = {"User-Agent": "yadheip-daily-audio-brief/1.0"}

# Patterns stripped from transcripts and final spoken output
BOILERPLATE_PATTERNS = [
    r"(?is)this message comes from.*?(?=this is npr news now|$)",
    r"(?is)want to hear this podcast without sponsor breaks\?.*?(?:plus\.npr\.org\.?|plus\.mpr\.org\.?|$)",
    r"(?is)amazon prime members can listen to npr news now.*?(?:plus\.npr\.org\.?|plus\.mpr\.org\.?|$)",
    r"(?i)\bthis is npr news now\.?\s*(?:the latest headlines,? every hour\.?)?",
    r"(?i)\blive from npr news[^.!?]{0,60}[.!?]?",
    r"(?i)\bi['’]m\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}[,.\s]+(?:npr news|with npr)[^.!?]{0,40}[.!?]?",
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


def sanitize_script(script_text: str) -> str:
    """Final deterministic cleanup for anchor leaks, typos, and TTS punctuation."""
    cleaned = script_text
    for pattern in BOILERPLATE_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned)

    cleaned = re.sub(r"\ba today ceasefire\b", "a two-day ceasefire", cleaned, flags=re.I)
    cleaned = re.sub(r"\bthe today ceasefire\b", "the two-day ceasefire", cleaned, flags=re.I)
    cleaned = re.sub(r"\bwill also is continuing\b", "will also continue", cleaned, flags=re.I)
    cleaned = re.sub(r"\b([A-Za-z]+)\s+\1\b", r"\1", cleaned, flags=re.I)

    # Strip markdown/TTS-hostile artifacts
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    cleaned = re.sub(r",\s*\.", ".", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"\s*—\s*", ", ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines())
    return cleaned.strip()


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


def _extract_entities(text: str) -> set[str]:
    caps = re.findall(r"\b[A-Z][a-z]{2,}\b", text)
    nums = re.findall(r"\b\d+(?:\.\d+)?%?\b", text)
    ents = {c.lower() for c in caps if c.lower() not in STOPWORDS}
    ents.update(nums)
    return ents


def extract_npr_ledger(npr_transcripts: list[str]) -> list[str]:
    """Deterministically extract and deduplicate one-line NPR News Now story entries."""
    candidate_segments: list[str] = []
    story_starters = (
        "Meanwhile,",
        "In ",
        "Officials ",
        "President ",
        "California",
        "Russia",
        "Ukraine",
        "Great Britain",
        "Emergency rooms",
        "Mortgage rates",
        "Wall Street",
        "Stock",
        "China",
        "The National",
        "The Federal",
        "The Department",
        "New restrictions",
        "More than",
        "A federal",
        "A powerful",
        "One of",
        "At least",
        "Imagine",
        "2026 ",
        "Today marks",
        "French President",
        "EPA administrator",
    )

    for raw_text in npr_transcripts:
        cleaned = strip_sponsor_boilerplate(raw_text)
        cleaned = re.sub(
            r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?,\s*NPR News(?:,\s*[A-Za-z\s]+)?\.",
            " |SPLIT| ",
            cleaned,
        )
        for starter in story_starters:
            cleaned = cleaned.replace(f" {starter}", f" |SPLIT| {starter}")

        for seg in cleaned.split("|SPLIT|"):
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
    ledger_entities: list[set[str]] = []

    for entry in candidate_segments:
        kws = _extract_keywords(entry)
        ents = _extract_entities(entry)
        if len(kws) < 3:
            continue
        is_dup = False
        for existing_kws, existing_ents in zip(ledger_keywords, ledger_entities):
            union_len = len(kws | existing_kws) or 1
            jaccard = len(kws & existing_kws) / union_len
            overlap = len(kws & existing_kws)
            denom = max(1, min(len(kws), len(existing_kws)))
            ent_overlap = (
                len(ents & existing_ents) / max(1, min(len(ents), len(existing_ents)))
                if ents and existing_ents
                else 0.0
            )
            if jaccard >= 0.35 or (overlap / denom >= 0.50 and ent_overlap >= 0.40):
                is_dup = True
                break
        if not is_dup:
            ledger.append(entry)
            ledger_keywords.append(kws)
            ledger_entities.append(ents)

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
            for k in keys:
                by_key[k] = found
    return by_key


def _transcribe_audio_fallback(client: genai.Client, audio_url: str, title: str) -> str:
    with tempfile.TemporaryDirectory() as tmp_dir:
        mp3_path = Path(tmp_dir) / "episode.mp3"
        mp3_path.write_bytes(_fetch_bytes(audio_url, timeout=90))

        uploaded = client.files.upload(file=str(mp3_path))
        try:
            last_err = None
            for attempt in range(1, 4):
                try:
                    response = client.models.generate_content(
                        model=TRANSCRIBE_MODEL,
                        contents=[
                            uploaded,
                            "Transcribe this news podcast accurately as plain text with no timestamps, speaker labels, or filler.",
                        ],
                    )
                    return clean_transcript_text(response.text or "", "text/plain")
                except Exception as exc:
                    last_err = exc
                    log(
                        f"Warning: transcribe attempt {attempt}/3 failed for '{title}' "
                        f"({audio_url}): {exc}"
                    )
                    time.sleep(5 * attempt)
            raise RuntimeError(f"All transcribe attempts failed: {last_err}")
        finally:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass


def _load_manifest() -> dict:
    if not MANIFEST_PATH.exists():
        return {"transcripts": {}, "scripts": {}}
    try:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"transcripts": {}, "scripts": {}}

    if isinstance(data, dict) and "transcripts" not in data and "scripts" not in data:
        return {"transcripts": data, "scripts": {}}

    data.setdefault("transcripts", {})
    data.setdefault("scripts", {})
    return data


def _save_manifest(manifest: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _prune_cache(manifest: dict, now_dt: datetime.datetime) -> None:
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = now_dt - datetime.timedelta(days=KEEP_DAYS)

    transcripts_meta: dict[str, dict] = manifest.get("transcripts", {})
    scripts_meta: dict[str, dict] = manifest.get("scripts", {})

    kept_transcript_files: set[str] = set()
    removed_transcripts = 0

    for key, meta in list(transcripts_meta.items()):
        try:
            cached_dt = datetime.datetime.fromisoformat(meta.get("cached_at", ""))
        except Exception:
            cached_dt = now_dt
        filename = meta.get("file", "")
        if cached_dt < cutoff:
            if filename:
                (TRANSCRIPTS_DIR / filename).unlink(missing_ok=True)
            del transcripts_meta[key]
            removed_transcripts += 1
        elif filename:
            kept_transcript_files.add(filename)

    for txt in TRANSCRIPTS_DIR.glob("*.txt"):
        if txt.name not in kept_transcript_files:
            txt.unlink(missing_ok=True)
            removed_transcripts += 1

    kept_script_files: set[str] = set()
    removed_scripts = 0

    for key, meta in list(scripts_meta.items()):
        try:
            cached_dt = datetime.datetime.fromisoformat(meta.get("cached_at", ""))
        except Exception:
            cached_dt = now_dt
        filename = meta.get("file", "")
        if cached_dt < cutoff:
            if filename:
                (SCRIPTS_DIR / filename).unlink(missing_ok=True)
            del scripts_meta[key]
            removed_scripts += 1
        elif filename:
            kept_script_files.add(filename)

    for txt in SCRIPTS_DIR.glob("*.txt"):
        if txt.name not in kept_script_files:
            txt.unlink(missing_ok=True)
            removed_scripts += 1

    manifest["transcripts"] = transcripts_meta
    manifest["scripts"] = scripts_meta
    _save_manifest(manifest)
    log(
        f"Cache pruned: transcripts {len(kept_transcript_files)} kept / {removed_transcripts} removed, "
        f"scripts {len(kept_script_files)} kept / {removed_scripts} removed."
    )


def save_script_to_cache(script_text: str, timestamp_slug: str, now_dt: datetime.datetime) -> Path:
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    script_file = SCRIPTS_DIR / f"script-{timestamp_slug}.txt"
    script_file.write_text(script_text, encoding="utf-8")

    manifest = _load_manifest()
    manifest["scripts"][timestamp_slug] = {
        "cached_at": now_dt.isoformat(),
        "file": script_file.name,
        "chars": len(script_text),
        "words": len(script_text.split()),
    }
    _save_manifest(manifest)
    log(f"Script output saved to cache: {script_file} ({len(script_text.split())} words)")
    return script_file


def _resolve_podcast_transcript(
    feed_url: str,
    entry,
    episode_key: str,
    audio_url: str | None,
    xml_transcripts: dict[str, list[tuple[str, str]]],
    transcripts_meta: dict[str, dict],
    now_dt: datetime.datetime,
    genai_client: genai.Client | None,
) -> tuple[str, str] | None:
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    txt_path = TRANSCRIPTS_DIR / f"{episode_key}.txt"
    title = (entry.get("title") or "Untitled").strip()

    if txt_path.exists():
        text = strip_sponsor_boilerplate(txt_path.read_text(encoding="utf-8"))
        transcripts_meta[episode_key] = {
            "feed_url": feed_url,
            "title": title,
            "cached_at": now_dt.isoformat(),
            "source_mode": "cache",
            "file": txt_path.name,
        }
        log(f"Transcript hit [cache]: '{title}' ({episode_key})")
        return text, "cache"

    candidates = xml_transcripts.get((entry.get("id") or "").strip(), []) or xml_transcripts.get(
        (audio_url or "").strip(), []
    )
    for t_url, mime in candidates:
        if not mime or any(t in mime for t in TRANSCRIPT_MIME_TYPES):
            try:
                raw = _fetch_bytes(t_url, timeout=30).decode("utf-8", errors="replace")
                cleaned = clean_transcript_text(raw, mime)
                if len(cleaned) > 100:
                    txt_path.write_text(cleaned, encoding="utf-8")
                    transcripts_meta[episode_key] = {
                        "feed_url": feed_url,
                        "title": title,
                        "cached_at": now_dt.isoformat(),
                        "source_mode": "feed-transcript",
                        "file": txt_path.name,
                    }
                    log(f"Transcript hit [feed-transcript]: '{title}' ({episode_key})")
                    return cleaned, "feed-transcript"
            except Exception as exc:
                log(f"Warning: feed transcript fetch failed for '{title}' ({t_url}): {exc}")
                continue

    if ALLOW_AUDIO_FALLBACK and audio_url and genai_client is not None:
        try:
            transcript = _transcribe_audio_fallback(genai_client, audio_url, title)
            if transcript:
                txt_path.write_text(transcript, encoding="utf-8")
                transcripts_meta[episode_key] = {
                    "feed_url": feed_url,
                    "title": title,
                    "cached_at": now_dt.isoformat(),
                    "source_mode": "audio-transcribed",
                    "file": txt_path.name,
                }
                log(f"Transcript hit [audio-transcribed]: '{title}' ({episode_key})")
                return transcript, "audio-transcribed"
        except Exception as exc:
            log(f"Warning: audio fallback failed for {feed_url} ('{title}'): {exc}")
    else:
        log(f"No transcript resolved for '{title}' (fallback={ALLOW_AUDIO_FALLBACK}, audio={bool(audio_url)})")

    return None


def collect_items(
    now_dt: datetime.datetime,
    genai_client: genai.Client | None = None,
) -> tuple[list[str], list[str], int]:
    """Returns (items, npr_news_now_transcripts, total_podcast_transcripts)."""
    lines: list[str] = []
    npr_transcripts: list[str] = []
    loaded_npr_keys: set[str] = set()
    total_podcast_transcripts = 0
    manifest = _load_manifest()
    transcripts_meta = manifest["transcripts"]

    for url in RSS_FEEDS:
        try:
            parsed = feedparser.parse(url)
            if getattr(parsed, "bozo", 0) and not parsed.entries:
                log(f"Warning: feed parse issue for {url}: {parsed.get('bozo_exception')}")
                continue
            source = parsed.feed.get("title") or url
            xml_transcripts = _extract_feed_transcripts(url) if url in PODCAST_TRANSCRIPT_FEEDS else {}
            seen_episode_keys: set[str] = set()
            podcast_transcript_count = 0
            max_podcasts = MAX_TRANSCRIPTS_PER_FEED.get(url, 6)
            count = 0
            skipped_age = 0
            skipped_filter = 0
            skipped_cap = 0

            for entry in parsed.entries:
                title = (entry.get("title") or "").strip()
                summary = (entry.get("summary") or "").strip()

                if not is_recent(entry, now_dt):
                    skipped_age += 1
                    continue
                if not title or not matches_filters(f"{title} {summary}"):
                    skipped_filter += 1
                    continue

                if url not in PODCAST_TRANSCRIPT_FEEDS and count >= MAX_ITEMS_PER_FEED:
                    skipped_cap += 1
                    continue

                detail = summary[:500]
                if url in PODCAST_TRANSCRIPT_FEEDS:
                    if podcast_transcript_count < max_podcasts:
                        audio_url = _get_enclosure_url(entry)
                        ep_key = _episode_key(url, entry, audio_url)
                        if ep_key not in seen_episode_keys:
                            resolved = _resolve_podcast_transcript(
                                url,
                                entry,
                                ep_key,
                                audio_url,
                                xml_transcripts,
                                transcripts_meta,
                                now_dt,
                                genai_client,
                            )
                            if resolved:
                                seen_episode_keys.add(ep_key)
                                podcast_transcript_count += 1
                                total_podcast_transcripts += 1
                                transcript_text, mode = resolved
                                if url == NPR_NEWS_NOW_URL:
                                    npr_transcripts.append(transcript_text)
                                    loaded_npr_keys.add(ep_key)
                                detail = f"{detail} | Transcript ({mode}): {transcript_text[:MAX_TRANSCRIPT_CHARS]}"
                    else:
                        skipped_cap += 1

                lines.append(f"[{source}] {title}: {detail}")
                count += 1

            log(
                f"Feed '{source}' ({url}): {len(parsed.entries)} total, "
                f"{count} kept, {skipped_age} old (>{MAX_AGE_HOURS}h), "
                f"{skipped_filter} filtered, {skipped_cap} capped, "
                f"{podcast_transcript_count}/{max_podcasts} transcripts resolved."
            )
        except Exception as exc:
            log(f"Warning: skipping feed {url} due to error: {exc}")

    # Load any older NPR News Now transcripts still inside MAX_AGE_HOURS from .cache/manifest.json
    cutoff = now_dt - datetime.timedelta(hours=MAX_AGE_HOURS)
    backfilled_npr = 0
    for ep_key, meta in transcripts_meta.items():
        if ep_key in loaded_npr_keys:
            continue
        if meta.get("feed_url") != NPR_NEWS_NOW_URL:
            continue
        try:
            cached_dt = datetime.datetime.fromisoformat(meta.get("cached_at", ""))
        except Exception:
            continue
        if cached_dt < cutoff:
            continue
        filename = meta.get("file", "")
        if not filename:
            continue
        txt_path = TRANSCRIPTS_DIR / filename
        if not txt_path.exists():
            continue
        text = strip_sponsor_boilerplate(txt_path.read_text(encoding="utf-8"))
        if text:
            npr_transcripts.append(text)
            loaded_npr_keys.add(ep_key)
            backfilled_npr += 1
            total_podcast_transcripts += 1
            title = meta.get("title", ep_key)
            lines.append(f"[NPR News Now (cached-24h)] {title}: | Transcript (cache): {text[:MAX_TRANSCRIPT_CHARS]}")

    if backfilled_npr:
        log(f"Backfilled {backfilled_npr} NPR News Now transcripts from cache (within last {MAX_AGE_HOURS}h).")

    _prune_cache(manifest, now_dt)
    return lines, npr_transcripts, total_podcast_transcripts


def compute_word_target(item_count: int, podcast_count: int, ledger_count: int) -> tuple[int, int]:
    """Scale target word count dynamically when volume is high."""
    if podcast_count > 6 or ledger_count >= 18:
        return 2600, 3000
    if item_count >= 25 or ledger_count >= 12:
        return 2100, 2500
    return 1800, 2100


def summarize_for_audio(
    items: list[str],
    npr_ledger: list[str],
    podcast_count: int,
    client: genai.Client,
) -> str:
    today_est = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%A, %B %d, %Y")
    min_words, max_words = compute_word_target(len(items), podcast_count, len(npr_ledger))

    ledger_block = ""
    if npr_ledger:
        numbered = "\n".join(f"{idx}. {line}" for idx, line in enumerate(npr_ledger, start=1))
        ledger_block = (
            "MANDATORY NPR_NEWS_NOW_LEDGER (cover EVERY numbered entry in at least one clear "
            "spoken sentence, even when grouping related topics—do NOT omit closing items, "
            "obituaries, science/tech, or international briefs):\n"
            f"{numbered}\n\n"
        )

    prompt = (
        f"Today is {today_est}. Open the briefing with 'Good morning. Today is {today_est}.' "
        "Do NOT include any radio anchor intro, name, or location (never say 'Live from NPR News' or 'I'm [name]').\n\n"
        f"Write a spoken news briefing targeting {min_words} to {max_words} words. "
        "Match the speech cadence to traditional morning news outlets using natural spoken sentences only—"
        "no bullet points, asterisks, markdown, URLs, sponsors, duplicate stories, or 'welcome back' filler. "
        "Keep every figure, count, and percentage exact to the source items (never drop or add a zero). "
        "Double-check all titles and roles so you never swap offices between people (e.g., House vs. Senate leaders). "
        "Update relative time phrases from earlier reports to match today's date (use past tense for events that "
        "already happened yesterday or overnight). "
        "Group related items smoothly, keep each topic in its own matching paragraph (never append unrelated "
        "news onto obituaries or cultural items), mention each distinct metric (such as mortgage rates) only once, "
        "and end with a brief sign-off.\n\n"
        + ledger_block
        + "SOURCE ITEMS:\n"
        + "\n".join(items)
    )
    log(
        f"Sending {len(items)} items + {len(npr_ledger)} ledger entries to {SUMMARY_MODEL} "
        f"(target={min_words}-{max_words} words)..."
    )
    response = client.models.generate_content(
        model=SUMMARY_MODEL,
        contents=prompt,
    )
    return (response.text or "").strip()


def verify_and_repair_coverage(
    script_text: str,
    npr_ledger: list[str],
    client: genai.Client,
) -> str:
    """Cheap keyword/entity check against the ledger + retry-backed repair pass if entries are missing."""
    if not npr_ledger or not script_text:
        return script_text

    today_est = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%A, %B %d, %Y")
    script_lower = script_text.lower()
    script_words = set(re.findall(r"[a-z]{4,}", script_lower))
    missing: list[str] = []

    for idx, entry in enumerate(npr_ledger, start=1):
        kws = _extract_keywords(entry)
        if not kws:
            continue
        hits = len(kws & script_words)
        ratio = hits / len(kws)
        if hits < 2 and ratio < 0.35:
            missing.append(f"{idx}. {entry}")

    if not missing:
        log(f"Coverage check passed: all {len(npr_ledger)} NPR News Now ledger entries matched.")
        return script_text

    log(f"Coverage check found {len(missing)} potentially missing ledger entries; running repair pass...")
    repair_prompt = (
        f"Today is {today_est}. The spoken news script below may be missing a few stories from the NPR News Now ledger. "
        "For each item in MISSING STORIES TO ADD:\n"
        "1. If that topic or fact (such as mortgage rates, a specific bill, or an international story) is "
        "already covered anywhere in CURRENT SCRIPT, skip it so nothing is repeated.\n"
        "2. Otherwise, smoothly weave it into the paragraph on that SAME topic in one natural, grammatically "
        "clean spoken sentence. If no paragraph matches the topic, place it in its own brief standalone paragraph—"
        "never tack unrelated news onto obituaries, cultural items, or unrelated foreign stories.\n"
        "3. Preserve exact numbers, counts, percentages, and official titles from the source text "
        "(do not swap offices between people or alter digits).\n"
        "4. Adjust stale relative time phrases from earlier reports to match today's date (use past tense for "
        "events from yesterday or overnight).\n"
        "5. Do NOT add any anchor sign-in like 'Live from NPR News' or 'I'm [name]', no bullet points, "
        "no markdown, and no filler. Fix any obvious typos or duplicate mentions you encounter.\n\n"
        "MISSING STORIES TO ADD:\n"
        + "\n".join(missing)
        + "\n\nCURRENT SCRIPT:\n"
        + script_text
    )

    last_err = None
    orig_words = len(script_text.split())
    for attempt in range(1, 4):
        try:
            response = client.models.generate_content(
                model=SUMMARY_MODEL,
                contents=repair_prompt,
            )
            repaired = (response.text or "").strip()
            if repaired and len(repaired.split()) >= int(orig_words * 0.95):
                log(
                    f"Coverage repair applied on attempt {attempt}/3 "
                    f"({orig_words} -> {len(repaired.split())} words)."
                )
                return repaired
            return script_text
        except Exception as exc:
            last_err = exc
            log(f"Warning: coverage repair attempt {attempt}/3 failed: {exc}")
            if attempt < 3:
                time.sleep(5 * attempt)

    log(f"Warning: coverage repair call failed after 3 attempts: {last_err}")
    return script_text


def proofread_for_tts(script_text: str, client: genai.Client) -> str:
    """Copy-edit pass for grammar, sentence flow, splice cleanup, and TTS readability."""
    if not ENABLE_GRAMMAR_PASS or not script_text:
        return script_text

    today_est = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%A, %B %d, %Y")
    orig_words = len(script_text.split())
    prompt = (
        f"Today is {today_est}. Proofread and polish this news briefing strictly for grammar, "
        "natural spoken rhythm, and text-to-speech pronunciation.\n"
        "Rules:\n"
        "- Fix grammar errors, subject-verb agreement, doubled words, and awkward repair-pass splices.\n"
        "- Move or separate any stray sentence that does not match its paragraph's topic (for example, "
        "never leave unrelated security/detention notes attached to obituaries).\n"
        "- Normalize TTS-awkward formatting into smooth spoken text (spell out '%' as 'percent' when "
        "natural, remove markdown/slashes/parentheses, keep clean pauses between paragraphs).\n"
        "- Do NOT add new facts, drop stories, alter numbers/percentages, or introduce radio anchor sign-ins.\n"
        "- Return only the polished spoken script.\n\n"
        "SCRIPT:\n"
        + script_text
    )

    last_err = None
    for attempt in range(1, 4):
        try:
            response = client.models.generate_content(
                model=SUMMARY_MODEL,
                contents=prompt,
            )
            polished = (response.text or "").strip()
            if polished and len(polished.split()) >= int(orig_words * 0.90):
                log(
                    f"TTS grammar pass applied on attempt {attempt}/3 "
                    f"({orig_words} -> {len(polished.split())} words)."
                )
                return polished
            log("Warning: TTS grammar pass output too short; keeping previous script.")
            return script_text
        except Exception as exc:
            last_err = exc
            log(f"Warning: TTS grammar pass attempt {attempt}/3 failed: {exc}")
            if attempt < 3:
                time.sleep(5 * attempt)

    log(f"Warning: TTS grammar pass failed after 3 attempts ({last_err}); keeping previous script.")
    return script_text


def synthesize_mp3(script_text: str, out_file: Path) -> None:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    txt_file = out_file.with_suffix(".txt")
    txt_file.write_text(script_text, encoding="utf-8")

    try:
        last_err = None
        for voice in VOICES:
            for attempt in range(1, 4):
                try:
                    log(f"Synthesizing MP3 with edge-tts (voice={voice}, attempt={attempt}/3)...")
                    subprocess.run(
                        [
                            "edge-tts",
                            "--voice",
                            voice,
                            "--file",
                            str(txt_file),
                            "--write-media",
                            str(out_file),
                        ],
                        check=True,
                    )
                    if out_file.exists() and out_file.stat().st_size > 0:
                        log(f"MP3 generated: {out_file.name} ({out_file.stat().st_size} bytes)")
                        return
                except subprocess.CalledProcessError as exc:
                    last_err = exc
                    log(f"Warning: edge-tts failed (voice={voice}, attempt={attempt}), retrying...")
                    time.sleep(3 * attempt)
        raise RuntimeError(f"All edge-tts attempts failed: {last_err}")
    finally:
        txt_file.unlink(missing_ok=True)


def cleanup_old_mp3s(keep_files: set[str]) -> None:
    if not EPISODES_DIR.exists():
        return
    for mp3 in EPISODES_DIR.glob("*.mp3"):
        if mp3.name not in keep_files:
            mp3.unlink(missing_ok=True)


def build_item_element(mp3_file: Path, now_dt: datetime.datetime) -> ET.Element:
    pub_date = email.utils.format_datetime(now_dt)
    guid = f"daily-brief-{now_dt.strftime('%Y-%m-%d-%H%M%S')}"
    audio_url = f"{PAGES_BASE_URL}/episodes/{mp3_file.name}"
    file_size = str(mp3_file.stat().st_size)

    item = ET.Element("item")
    ET.SubElement(item, "title").text = f"Daily Brief - {now_dt.strftime('%b %d, %Y')}"
    ET.SubElement(item, "pubDate").text = pub_date
    ET.SubElement(item, "guid", isPermaLink="false").text = guid
    ET.SubElement(
        item,
        "enclosure",
        url=audio_url,
        length=file_size,
        type="audio/mpeg",
    )
    return item


def write_rss_feed(mp3_file: Path, now_dt: datetime.datetime) -> None:
    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    pub_date = email.utils.format_datetime(now_dt)

    existing_items: list[ET.Element] = []
    if FEED_PATH.exists():
        try:
            old_tree = ET.parse(FEED_PATH)
            old_channel = old_tree.getroot().find("channel")
            if old_channel is not None:
                for old_item in old_channel.findall("item"):
                    enclosure = old_item.find("enclosure")
                    enc_url = enclosure.attrib.get("url", "") if enclosure is not None else ""
                    if not enc_url.endswith(f"/episodes/{mp3_file.name}"):
                        existing_items.append(old_item)
        except ET.ParseError:
            pass

    new_item = build_item_element(mp3_file, now_dt)
    kept_items = [new_item] + existing_items[: max(KEEP_DAYS - 1, 0)]

    keep_mp3_names = {mp3_file.name}
    for it in kept_items:
        enc = it.find("enclosure")
        if enc is not None:
            url = enc.attrib.get("url", "")
            if "/episodes/" in url:
                keep_mp3_names.add(url.rsplit("/episodes/", 1)[-1])

    cleanup_old_mp3s(keep_mp3_names)

    rss = ET.Element(
        "rss",
        version="2.0",
        attrib={"xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"},
    )
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Personal Daily Brief"
    ET.SubElement(channel, "link").text = PAGES_BASE_URL or "https://example.com"
    ET.SubElement(channel, "description").text = "Automated daily headline summary"
    ET.SubElement(channel, "language").text = "en-us"
    ET.SubElement(channel, "lastBuildDate").text = pub_date

    for it in kept_items:
        channel.append(it)

    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    tree.write(FEED_PATH, encoding="utf-8", xml_declaration=True)
    log(f"RSS feed updated at {FEED_PATH} ({len(kept_items)} items kept).")


def main() -> None:
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    cache_only = "--cache-only" in sys.argv
    log(
        f"Starting daily brief run (UTC={now_dt.isoformat()}, "
        f"MAX_AGE_HOURS={MAX_AGE_HOURS}, cache_only={cache_only})."
    )
    client = genai.Client()

    items, npr_transcripts, podcast_count = collect_items(now_dt, genai_client=client)
    if cache_only:
        log("Cache-only mode complete; skipping summarization, TTS, and RSS update.")
        return

    if not items:
        raise RuntimeError("No recent RSS items found.")

    npr_ledger = extract_npr_ledger(npr_transcripts)
    script_text = summarize_for_audio(items, npr_ledger, podcast_count, client=client)
    if not script_text:
        raise RuntimeError("Empty summary returned by Gemini.")

    script_text = verify_and_repair_coverage(script_text, npr_ledger, client=client)
    script_text = proofread_for_tts(script_text, client=client)
    script_text = sanitize_script(script_text)

    timestamp_slug = now_dt.strftime("%Y-%m-%d-%H%M%S")
    save_script_to_cache(script_text, timestamp_slug, now_dt)

    mp3_path = EPISODES_DIR / f"brief-{timestamp_slug}.mp3"
    synthesize_mp3(script_text, mp3_path)
    write_rss_feed(mp3_path, now_dt)
    log("Daily brief run completed successfully.")


if __name__ == "__main__":
    main()
