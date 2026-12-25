import datetime
import email.utils
import os
import subprocess
import time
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

INCLUDE_KEYWORDS = []
EXCLUDE_KEYWORDS = ["sponsored"]

MAX_ITEMS_PER_FEED = 12
MAX_AGE_HOURS = 36
KEEP_DAYS = 2
VOICES = [
    "en-US-AndrewNeural",
    "en-US-ChristopherNeural",
    "en-US-AriaNeural",
]

ROOT = Path(__file__).resolve().parent.parent
EPISODES_DIR = ROOT / "episodes"
FEED_DIR = ROOT / "feed"

PAGES_BASE_URL = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
FEED_TOKEN = os.environ.get("FEED_TOKEN", "").strip()
FEED_FILENAME = f"podcast-{FEED_TOKEN}.xml" if FEED_TOKEN else "podcast.xml"
FEED_PATH = FEED_DIR / FEED_FILENAME


def is_recent(entry) -> bool:
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=MAX_AGE_HOURS)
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


def collect_items() -> list[str]:
    lines = []
    for url in RSS_FEEDS:
        try:
            parsed = feedparser.parse(url)
            if getattr(parsed, "bozo", 0) and not parsed.entries:
                print(f"Warning: feed parse issue for {url}: {parsed.get('bozo_exception')}")
                continue
            source = parsed.feed.get("title") or url
            count = 0
            for entry in parsed.entries:
                if not is_recent(entry):
                    continue
                title = (entry.get("title") or "").strip()
                summary = (entry.get("summary") or "").strip()
                if title and matches_filters(f"{title} {summary}"):
                    lines.append(f"[{source}] {title}: {summary[:500]}")
                    count += 1
                    if count >= MAX_ITEMS_PER_FEED:
                        break
        except Exception as exc:
            print(f"Warning: skipping feed {url} due to error: {exc}")
    return lines

def summarize_for_audio(items: list[str]) -> str:
    today_est = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%A, %B %d, %Y")
    client = genai.Client()
    prompt = (
        f"Today is {today_est}. Open the briefing by greeting the listener with this exact day and date.\n\n"
        "Write a concise 10 to 15 minute spoken news briefing (1800 to 2100 words)"
        "Ensure focus on politics worldwide and economics"
        "make sure here are no fillers, sponsors or repeats in the headlines"
        "Keep the intro short and quick and match the speech cadence to traditional morning news outlets"
        "from these recent items. Use natural spoken sentences only—no bullet points, "
        "asterisks, markdown, URLs, or 'welcome back' filler. Group related items smoothly "
        "and end with a brief sign-off"
        + "\n".join(items)
    )
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    return (response.text or "").strip()

def synthesize_mp3(script_text: str, out_file: Path) -> None:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    txt_file = out_file.with_suffix(".txt")
    txt_file.write_text(script_text, encoding="utf-8")

    try:
        last_err = None
        for voice in VOICES:
            for attempt in range(1, 4):
                try:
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
                        return
                except subprocess.CalledProcessError as exc:
                    last_err = exc
                    print(f"Warning: edge-tts failed (voice={voice}, attempt={attempt}), retrying...")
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


def write_rss_feed(mp3_file: Path) -> None:
    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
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


def main() -> None:
    items = collect_items()
    if not items:
        raise RuntimeError("No recent RSS items found.")
    script_text = summarize_for_audio(items)
    if not script_text:
        raise RuntimeError("Empty summary returned by Gemini.")
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    timestamp_slug = now_dt.strftime("%Y-%m-%d-%H%M%S")
    mp3_path = EPISODES_DIR / f"brief-{timestamp_slug}.mp3"
    synthesize_mp3(script_text, mp3_path)
    write_rss_feed(mp3_path)


if __name__ == "__main__":
    main()
