#!/usr/bin/env python3
"""Build a complete RSS feed from public shifenxiyin.com episode pages."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import email.utils
import html
import html.parser
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SITE_URL = "https://shifenxiyin.com"
XIAOYUZHOU_ID = "66b4ec5e29b084247093375f"
XIAOYUZHOU_URL = "https://www.xiaoyuzhoufm.com"
SITEMAP_URL = f"{SITE_URL}/sitemap.xml"
OFFICIAL_FEED_URL = "https://feed.xyzfm.space/nc63kbv63kjh"
DEFAULT_FEED_URL = "https://jontian.github.io/shifenxiyin-rss/feed.xml"
USER_AGENT = "shifenxiyin-rss/1.0 (+https://github.com/JonTian/shifenxiyin-rss)"
UUID_PATH = re.compile(r"^https://shifenxiyin\.com/[0-9a-f-]{36}$")
MIN_EXPECTED_EPISODES = 78


class JsonLdParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_json_ld = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script" and values.get("type") == "application/ld+json":
            self.in_json_ld = True

    def handle_data(self, data: str) -> None:
        if self.in_json_ld:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.in_json_ld:
            self.in_json_ld = False


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read()


def fetch_official_feed() -> bytes:
    """Fetch RSS normally; reject HTML/block pages explicitly."""
    request = urllib.request.Request(
        OFFICIAL_FEED_URL, headers={"Accept": "application/rss+xml, application/xml, text/xml"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read()
        mime = response.headers.get_content_type()
        if mime == "text/html" or data.lstrip().lower().startswith((b"<!doctype html", b"<html")):
            raise ValueError(f"Publisher returned HTML instead of RSS (HTTP {response.status}, {mime})")
        return data


def sitemap_urls() -> list[str]:
    root = ET.fromstring(fetch(SITEMAP_URL))
    urls = [node.text.strip() for node in root.findall("{*}url/{*}loc") if node.text]
    return [url for url in urls if UUID_PATH.match(url)]


def existing_feed_item_count(path: Path) -> int:
    """Return the number of existing RSS items, or zero when no valid feed exists."""
    try:
        return len(ET.parse(path).findall("./channel/item"))
    except (ET.ParseError, OSError):
        return 0


def episodes_from_existing_feed(path: Path) -> list[dict[str, str]]:
    """Read previously published items so a truncated source cannot erase history."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return []

    itunes = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    content = "{http://purl.org/rss/1.0/modules/content/}"
    podcast = "{https://podcastindex.org/namespace/1.0}"
    episodes: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        enclosure = item.find("enclosure")
        image = item.find(f"{itunes}image")
        transcript = item.find(f"{podcast}transcript")
        url = item.findtext("guid") or item.findtext("link") or ""
        published = item.findtext("pubDate") or ""
        if not url or enclosure is None or not enclosure.get("url") or not published:
            continue
        try:
            published = email.utils.parsedate_to_datetime(published).isoformat()
        except (TypeError, ValueError):
            continue
        episodes.append(
            {
                "url": url,
                "title": item.findtext("title") or "",
                "description": item.findtext("description") or "",
                "content": item.findtext(f"{content}encoded") or item.findtext("description") or "",
                "published": published,
                "duration": item.findtext(f"{itunes}duration") or "",
                "image": image.get("href", "") if image is not None else "",
                "audio": enclosure.get("url", ""),
                "transcript": transcript.get("url", "") if transcript is not None else "",
            }
        )
    return episodes


def episode_from_page(url: str) -> dict[str, str]:
    parser = JsonLdParser()
    parser.feed(fetch(url).decode("utf-8"))
    if not parser.parts:
        raise ValueError(f"No JSON-LD found: {url}")
    payload = json.loads("".join(parser.parts))
    nodes = payload.get("@graph", [payload])
    episode = next(
        node
        for node in nodes
        if "PodcastEpisode" in ([node.get("@type")] if isinstance(node.get("@type"), str) else node.get("@type", []))
    )
    media = episode["associatedMedia"]
    return {
        "url": episode["url"],
        "title": episode["name"],
        "description": episode.get("description", ""),
        "content": episode.get("description", ""),
        "published": episode["datePublished"],
        "duration": episode.get("duration", ""),
        "image": episode.get("image", ""),
        "audio": media["contentUrl"],
        "transcript": f'{episode["url"]}.md',
    }


def xiaoyuzhou_episodes() -> list[dict[str, str]]:
    """Read free episodes from the public podcast page when the sitemap lags."""
    url = f"{XIAOYUZHOU_URL}/podcast/{XIAOYUZHOU_ID}"
    with urllib.request.urlopen(url, timeout=20) as response:
        page = response.read().decode("utf-8")
    script = re.search(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if script is None:
        raise ValueError("No episode data on the public podcast page")
    podcast = json.loads(script[1])["props"]["pageProps"]["podcast"]
    if podcast["pid"] != XIAOYUZHOU_ID:
        raise ValueError("Unexpected podcast ID")
    episodes = []
    for item in podcast["episodes"]:
        if (item.get("pid") != XIAOYUZHOU_ID or item.get("payType") != "FREE"
                or item.get("isPrivateMedia") is not False or item.get("status") != "NORMAL"):
            continue
        audio = (item.get("enclosure") or {}).get("url", "")
        eid = item.get("eid", "")
        media = urllib.parse.urlsplit(audio)
        if (not re.fullmatch(r"[0-9a-f]{24}", eid) or media.scheme != "https"
                or media.hostname != "media.xyzcdn.net"
                or not media.path.startswith(f"/{XIAOYUZHOU_ID}/")):
            print(f"Skipping unsupported public episode media: {eid}", file=sys.stderr)
            continue
        notes = item.get("shownotes") or item.get("description") or ""
        duration = item.get("duration")
        episodes.append({
            "url": f"{XIAOYUZHOU_URL}/episode/{eid}",
            "title": item["title"],
            "description": notes,
            "content": notes,
            "published": item["pubDate"],
            "duration": f"PT{duration}S" if isinstance(duration, int) and duration >= 0 else "",
            "image": (podcast.get("image") or {}).get("picUrl", ""),
            "audio": audio,
            "transcript": "",
        })
    return episodes


def episode_aliases(episode: dict[str, str]) -> set[str]:
    audio = episode["audio"]
    aliases = {episode_key(audio)}
    match = re.fullmatch(r"https://www\.xiaoyuzhoufm\.com/episode/([0-9a-f]{24})", episode["url"])
    if match:
        aliases.add(match[1])
    parts = urllib.parse.urlsplit(audio)
    if parts.hostname == "media.xyzcdn.net":
        aliases.add("media:" + parts.path)
    elif parts.hostname == "dts-api.xiaoyuzhoufm.com" and "/media.xyzcdn.net/" in parts.path:
        aliases.add("media:/" + parts.path.split("/media.xyzcdn.net/", 1)[1])
    return aliases


def episode_key(audio: str) -> str:
    """Identify the platform episode independently of editorial title changes."""
    match = re.search(r"/track/[0-9a-f]{24}/([0-9a-f]{24})/", audio)
    return match.group(1) if match else audio.split("?", 1)[0]


def official_episode_metadata() -> dict[str, dict[str, str]]:
    """Get publisher-authored descriptions for episodes still present in its RSS."""
    root = ET.fromstring(fetch_official_feed())
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("Publisher response is not an RSS channel")
    content = "{http://purl.org/rss/1.0/modules/content/}"
    metadata: dict[str, dict[str, str]] = {}
    for item in root.findall("./channel/item"):
        enclosure = item.find("enclosure")
        audio = enclosure.get("url", "") if enclosure is not None else ""
        if audio:
            notes = {
                "description": item.findtext("description") or "",
                "content": item.findtext(f"{content}encoded") or item.findtext("description") or "",
            }
            for alias in episode_aliases({"audio": audio, "url": item.findtext("link") or ""}):
                metadata[alias] = notes
    return metadata


def notes_score(value: str) -> tuple[int, int]:
    """Prefer more visible text, then links/images and formatting for equal text."""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", value))
    size = len(re.sub(r"\s+", "", plain))
    rich = len(re.findall(r"<(?:a|img|p|br|li|h[1-6])\b", value, flags=re.I))
    return size, rich


class NotesAssets(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.assets: set[tuple[str, str]] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        key = {"a": "href", "img": "src"}.get(tag)
        address = dict(attrs).get(key) if key else None
        if address and address.strip():
            self.assets.add((tag, address.strip()))


def notes_assets(value: str) -> set[tuple[str, str]]:
    parser = NotesAssets()
    parser.feed(value)
    parser.close()
    return parser.assets


def preserve_richer_notes(target: dict[str, str], candidate: dict[str, str]) -> bool:
    changed = False
    for field in ("description", "content"):
        value = candidate.get(field) or ""
        old = target.get(field) or ""
        if not value or value == old:
            continue
        old_assets = notes_assets(old)
        new_assets = notes_assets(value)
        if not old_assets <= new_assets:
            continue
        old_score, new_score = notes_score(old), notes_score(value)
        # Rich HTML can have slightly less visible text than its plain summary.
        adds_assets = old_assets < new_assets and 10 * new_score[0] >= 9 * old_score[0]
        if adds_assets or new_score > old_score:
            target[field] = value
            changed = True
    return changed


def public_detail_notes(episode: dict[str, str]) -> dict[str, str]:
    """Read publisher-authored notes from the public single-episode page."""
    url = episode["url"]
    eid = url.rsplit("/", 1)[-1]
    with urllib.request.urlopen(url, timeout=15) as response:
        page = response.read().decode("utf-8")
    script = re.search(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if script is None:
        raise ValueError("No public episode data")
    item = json.loads(script[1])["props"]["pageProps"]["episode"]
    if item.get("eid") != eid or item.get("pid") != XIAOYUZHOU_ID:
        raise ValueError("Unexpected episode or podcast ID")
    # Xiaoyuzhou's plain description omits the publisher's clickable links.
    notes = next((v for v in (item.get("shownotes"), item.get("description"))
                  if isinstance(v, str) and v.strip()), "")
    return {"description": notes, "content": notes}


def rfc2822(value: str) -> str:
    timestamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return email.utils.format_datetime(timestamp)


def itunes_duration(value: str) -> str:
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value)
    if not match:
        return value
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}" if total >= 3600 else f"{total // 60}:{total % 60:02d}"


def add(parent: ET.Element, name: str, text: str | None = None, **attrs: str) -> ET.Element:
    node = ET.SubElement(parent, name, attrs)
    if text is not None:
        node.text = text
    return node


def build_feed(episodes: list[dict[str, str]], output: Path) -> None:
    ET.register_namespace("atom", "http://www.w3.org/2005/Atom")
    ET.register_namespace("itunes", "http://www.itunes.com/dtds/podcast-1.0.dtd")
    ET.register_namespace("content", "http://purl.org/rss/1.0/modules/content/")
    ET.register_namespace("podcast", "https://podcastindex.org/namespace/1.0")
    root = ET.Element("rss", {"version": "2.0"})
    channel = add(root, "channel")
    feed_url = os.environ.get("FEED_URL", DEFAULT_FEED_URL)
    add(channel, "title", "十分吸引（完整历史归档）")
    add(channel, "link", SITE_URL)
    add(channel, "description", "《十分吸引》公开节目完整历史索引；音频直接引用原发布方公开地址。")
    add(channel, "language", "zh-cn")
    add(channel, "generator", "shifenxiyin-rss")
    add(channel, "{http://www.w3.org/2005/Atom}link", href=feed_url, rel="self", type="application/rss+xml")
    add(channel, "{http://www.itunes.com/dtds/podcast-1.0.dtd}author", "敏-姐")
    add(channel, "{http://www.itunes.com/dtds/podcast-1.0.dtd}explicit", "false")
    if episodes:
        add(channel, "lastBuildDate", rfc2822(max(item["published"] for item in episodes)))
        add(channel, "{http://www.itunes.com/dtds/podcast-1.0.dtd}image", href=episodes[0]["image"])

    for episode in sorted(episodes, key=lambda item: item["published"], reverse=True):
        item = add(channel, "item")
        add(item, "title", episode["title"])
        add(item, "link", episode["url"])
        add(item, "guid", episode["url"], isPermaLink="true")
        add(item, "pubDate", rfc2822(episode["published"]))
        add(item, "description", episode["description"])
        add(item, "{http://purl.org/rss/1.0/modules/content/}encoded", episode.get("content", episode["description"]))
        add(item, "enclosure", url=episode["audio"], type="audio/mp4", length="0")
        add(item, "{http://www.itunes.com/dtds/podcast-1.0.dtd}duration", itunes_duration(episode["duration"]))
        add(item, "{http://www.itunes.com/dtds/podcast-1.0.dtd}explicit", "false")
        if episode["image"]:
            add(item, "{http://www.itunes.com/dtds/podcast-1.0.dtd}image", href=episode["image"])
        if episode.get("transcript"):
            add(
                item,
                "{https://podcastindex.org/namespace/1.0}transcript",
                url=episode["transcript"],
                type="text/markdown",
            )

    ET.indent(root, space="  ")
    output.write_bytes(b"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n" + ET.tostring(root, encoding="utf-8"))


def validate_archive_assets(existing: list[dict[str, str]], generated: list[dict[str, str]]) -> None:
    by_guid = {episode["url"]: episode for episode in generated}
    for previous in existing:
        guid = previous["url"]
        if guid not in by_guid:
            raise ValueError(f"Missing archived episode {guid}")
        current = by_guid[guid]
        for field in ("description", "content"):
            if not notes_assets(previous[field]) <= notes_assets(current[field]):
                raise ValueError(f"Archived links or images missing for {guid} ({field})")


def main() -> int:
    urls = sitemap_urls()
    output = Path(os.environ.get("OUTPUT", "public/feed.xml"))
    existing = episodes_from_existing_feed(output)
    if len(urls) < MIN_EXPECTED_EPISODES and len(existing) < MIN_EXPECTED_EPISODES:
        print(
            f"Source exposes only {len(urls)} episode(s), and no complete existing feed is available.",
            file=sys.stderr,
        )
        return 1
    episodes: list[dict[str, str]] = []
    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        future_urls = {pool.submit(episode_from_page, url): url for url in urls}
        for future in concurrent.futures.as_completed(future_urls):
            url = future_urls[future]
            try:
                episodes.append(future.result())
            except Exception as exc:  # keep all failures visible in CI
                failures.append(f"{url}: {exc}")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1

    try:
        publisher_metadata = official_episode_metadata()
    except Exception as exc:
        print(f"Could not read publisher feed; retaining page summaries: {exc}", file=sys.stderr)
        publisher_metadata = {}
    archived = {episode["url"]: episode for episode in existing}
    archived_by_alias = {alias: episode for episode in existing for alias in episode_aliases(episode)}
    for episode in episodes:
        # Keep an already published GUID if a transcript page appears later.
        previous = next((archived_by_alias[a] for a in sorted(episode_aliases(episode))
                         if a in archived_by_alias), None)
        if previous:
            episode["url"] = previous["url"]
            fresh = {field: episode.get(field, "") for field in ("description", "content")}
            episode.update({field: previous.get(field, "") for field in fresh})
            preserve_richer_notes(episode, fresh)
            if not episode.get("transcript"):
                episode["transcript"] = previous.get("transcript", "")

    # The source currently lists only recent episodes.  Refresh those entries while
    # retaining every archived item already in the published feed.
    merged = {episode["url"]: episode for episode in existing}
    merged.update({episode["url"]: episode for episode in episodes})
    try:
        public_episodes = xiaoyuzhou_episodes()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Could not read public Xiaoyuzhou episodes: {exc}", file=sys.stderr)
        public_episodes = []
    known = {alias: episode for episode in merged.values() for alias in episode_aliases(episode)}
    added = 0
    public_matched = 0
    public_updated = 0
    detail_ok = 0
    # Limit detail requests to the newest 12 public episodes and use bounded concurrency.
    recent = sorted(public_episodes, key=lambda e: e["published"], reverse=True)[:12]
    detail_notes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {pool.submit(public_detail_notes, e): e for e in recent}
        for future in concurrent.futures.as_completed(jobs):
            episode = jobs[future]
            try:
                notes = future.result()
                if notes["content"]:
                    detail_notes[episode["url"]] = notes
                    detail_ok += 1
            except Exception as exc:
                print(f"Public detail notes unavailable for {episode['title']}: {exc}", file=sys.stderr)
    for episode in public_episodes:
        aliases = episode_aliases(episode)
        target = merged.get(episode["url"])
        if target is None:
            matches = {known[a]["url"]: known[a] for a in aliases if a in known}
            if len(matches) > 1:
                print(f"Conflicting episode aliases; skipping {episode['title']}", file=sys.stderr)
                continue
            target = next(iter(matches.values()), None)
        if target is None:
            target = episode
            merged[target["url"]] = target
            added += 1
        else:
            public_matched += 1
        changed = preserve_richer_notes(target, episode)
        if preserve_richer_notes(target, detail_notes.get(episode["url"], {})):
            changed = True
        if changed:
            public_updated += 1
        for alias in aliases:
            known[alias] = target
    print(f"Added {added} missing episodes from the public Xiaoyuzhou page.")
    print(f"Public notes: {detail_ok}/{len(recent)} detail pages available, "
          f"{public_matched} existing episodes matched, {public_updated} notes upgraded.")

    # Enrich the entire merged archive, not only the current transcript-site entries.
    publisher_matched = 0
    publisher_updated = 0
    for episode in merged.values():
        for alias in sorted(episode_aliases(episode)):
            publisher = publisher_metadata.get(alias)
            if publisher is not None:
                publisher_matched += 1
                if preserve_richer_notes(episode, publisher):
                    publisher_updated += 1
                break
    print(f"Publisher notes: {publisher_matched}/{len(merged)} archive episodes matched, "
          f"{publisher_updated} notes upgraded.")
    if len(merged) < max(MIN_EXPECTED_EPISODES, len(existing)):
        print("Merged feed would lose archived episodes; refusing to publish.", file=sys.stderr)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        candidate = Path(directory) / output.name
        build_feed(list(merged.values()), candidate)
        try:
            validate_archive_assets(existing, episodes_from_existing_feed(candidate))
        except ValueError as exc:
            print(f"{exc}; refusing to publish.", file=sys.stderr)
            return 1
        candidate.replace(output)
    print(
        f"Generated {output} with {len(merged)} episodes "
        f"({len(episodes)} refreshed from source, {len(existing)} retained)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
