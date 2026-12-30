#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]

import sys

sys.path.insert(0, str(ROOT))

from src.pipeline.dashboard_builder import asset_cache_token, refresh_index_asset_versions, write_data_bundle
from src.pipeline.content_policy import tg_item_policy_reason, tg_reply_policy_reason
from src.pipeline.lazy_payloads import shard_tg_replies
from src.utils.io import write_json
from src.utils.network import configure_outbound_network


configure_outbound_network()


DEFAULT_BASE_URL = "https://codew1028.github.io/dt"
DEFAULT_DETAIL_DAYS = 60
DEFAULT_BUNDLE_DETAIL_DAYS = 7
SEARCH_INDEX_SCHEMA_VERSION = 1
SEARCH_SHARD_MAX_ITEMS = 600
STRUCTURED_TG_JSON_START_DATE = "2026-08-19"
KIND_LABELS = {
    "ai": "AI 日报",
    "tg": "TG 日报",
}
KIND_SLUGS = {
    "ai": "ai-daily",
    "tg": "tg-daily",
}
SENSITIVE_TEXT_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(ghp|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}", re.IGNORECASE),
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*[\"']?[A-Za-z0-9_./+=-]{24,}"),
]
TG_FILTER_REASON_LABELS = {
    "low_value_adult": "低俗成人向低价值内容",
    "short_status_chatter": "无摘要短状态闲聊",
}
TG_MARKDOWN_LINK_RE = re.compile(r"\[([^\]\n]{1,120})\]\((https?://[^)\s]+)\)", re.IGNORECASE)
TG_STANDALONE_SEPARATOR_RE = re.compile(r"^\s*[-—_]{2,}\s*$")
TG_TRAILING_CHANNEL_HANDLE_RE = re.compile(r"^@[A-Za-z0-9_]{3,32}$")
TG_RECOMMENDATION_LABELS = {
    "AI探索",
    "AI探索站",
    "Hermes/OpenClaw",
    "优质资源",
    "优质信息",
    "优质内容",
    "优质「资源」",
    "优质「内容」",
    "出海赚美金",
    "内幕消息",
    "你不知道的内幕消息🌳",
    "互联网从业者专属",
    "副业搞钱",
    "在花频道",
    "茶馆水群",
    "投稿通道",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Diting AI/TG digest pages into dashboard JSON.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL.rstrip("/"), help="Published dt site base URL.")
    parser.add_argument("--source-dir", default="", help="Optional local dt checkout for tests/backfills.")
    parser.add_argument("--output-dir", default=str(ROOT / "public" / "dashboard-data"), help="Public dashboard data directory.")
    parser.add_argument("--detail-days", type=int, default=DEFAULT_DETAIL_DAYS, help="How many recent days per kind to parse into detail JSON.")
    parser.add_argument("--kind", action="append", choices=sorted(KIND_LABELS), help="Restrict detail sync to one or more digest kinds.")
    parser.add_argument("--date", action="append", help="Restrict detail sync to specific YYYY-MM-DD date(s). Repeat or comma-separate values.")
    args = parser.parse_args()

    source_dir = Path(args.source_dir).resolve() if args.source_dir else None
    base_url = args.base_url.rstrip("/")
    output_dir = Path(args.output_dir)
    target = output_dir / "dt-digests"
    target.mkdir(parents=True, exist_ok=True)
    requested_dates = parse_date_filters(args.date)

    search_index = load_search_index(base_url, source_dir)
    entries = digest_entries(search_index, base_url)
    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    requested_detail_entries = details_to_sync(entries, args.detail_days, args.kind, requested_dates)
    detail_entries = []
    empty_detail_keys = set()
    for entry in requested_detail_entries:
        daily = build_daily_detail(entry, base_url, source_dir, generated_at)
        daily_path = target / "daily" / entry["kind"] / f"{entry['date']}.json"
        if not daily.get("item_count"):
            daily_path.unlink(missing_ok=True)
            empty_detail_keys.add((entry["kind"], entry["date"]))
            continue
        if entry["kind"] == "tg":
            shard_tg_replies(daily, output_dir, entry["date"])
        daily = preserve_existing_detail_if_unchanged(daily_path, daily)
        write_json(str(daily_path), daily)
        entry["item_count"] = daily["item_count"]
        if daily.get("filtered_count"):
            entry["original_item_count"] = daily["original_item_count"]
            entry["filtered_count"] = daily["filtered_count"]
            entry["filter_summary"] = daily["filter_summary"]
        entry["detail_path"] = f"dashboard-data/dt-digests/daily/{entry['kind']}/{entry['date']}.json"
        entry["detail_available"] = True
        detail_entries.append(entry)

    if requested_dates:
        requested_keys = {(entry["kind"], entry["date"]) for entry in requested_detail_entries}
        entries = merge_targeted_digest_entries(
            load_existing_digest_index(target / "index.json"),
            detail_entries,
            requested_keys,
        )
    elif empty_detail_keys:
        entries = [
            entry
            for entry in entries
            if (entry["kind"], entry["date"]) not in empty_detail_keys
        ]
    targeted_keys = {
        (entry["kind"], entry["date"])
        for entry in detail_entries
    } if requested_dates else None

    existing_details = {
        path.relative_to(output_dir).as_posix()
        for path in (target / "daily").glob("*/*.json")
    }
    for entry in entries:
        detail_path = f"dt-digests/daily/{entry['kind']}/{entry['date']}.json"
        if "detail_path" not in entry and detail_path in existing_details:
            entry["detail_path"] = f"dashboard-data/{detail_path}"
            entry["detail_available"] = True
        if entry.get("detail_available") and (targeted_keys is None or (entry.get("kind"), entry.get("date")) in targeted_keys):
            apply_existing_detail_metadata(entry, output_dir / detail_path)
        entry.setdefault("detail_available", False)

    index = build_digest_index(entries, generated_at, base_url, args.detail_days)
    write_json(str(target / "index.json"), index)
    build_diting_search_indexes(target, entries, generated_at)
    if not shared_asset_rebuild_deferred():
        update_data_bundle(output_dir)
        refresh_index_asset_versions(output_dir.parent / "index.html", asset_cache_token(index["latest_date"] or "dt-digests", generated_at))

    print(
        "Synced Diting digests: "
        f"AI {index['counts']['ai']} / TG {index['counts']['tg']} "
        f"(details {len(detail_entries)}, latest {index['latest_date']})."
    )


def load_search_index(base_url: str, source_dir: Path | None) -> list[dict[str, Any]]:
    if source_dir:
        path = source_dir / "search-index.json"
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(fetch_text(f"{base_url}/search-index.json"))


def fetch_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "BrandRadarDigestSync/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def read_page(filename: str, base_url: str, source_dir: Path | None) -> str:
    if source_dir:
        return (source_dir / safe_relative_path(filename)).read_text(encoding="utf-8")
    if re.match(r"^https?://", filename, flags=re.IGNORECASE):
        return fetch_text(filename)
    return fetch_text(f"{base_url}/{urllib.request.pathname2url(filename)}")


def read_optional_page(filename: str, base_url: str, source_dir: Path | None) -> str | None:
    try:
        return read_page(filename, base_url, source_dir)
    except (FileNotFoundError, OSError, urllib.error.URLError, urllib.error.HTTPError, ValueError):
        return None


def digest_entries(search_index: list[dict[str, Any]], base_url: str) -> list[dict[str, Any]]:
    entries = []
    for item in search_index:
        filename = str(item.get("f") or "")
        kind, date = digest_kind_and_date(filename)
        if not kind or not date:
            continue
        body = str(item.get("b") or "")
        item_count, section_count = digest_counts_from_body(body, kind)
        entry = {
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "date": date,
            "file": filename,
            "title": KIND_LABELS[kind],
            "source_url": f"{base_url}/{urllib.request.pathname2url(filename)}",
            "search_text_hash": sha256_text(body),
            "body_preview": redact_sensitive_text(compact_text(body))[:240],
            "item_count": item_count,
            "section_count": section_count,
        }
        json_url = str(item.get("json_url") or "").strip()
        if kind == "tg" and (item.get("has_json") or json_url):
            entry["has_json"] = True
            entry["json_url"] = safe_relative_path(json_url or inferred_tg_json_filename(filename))
        entries.append(entry)
    entries.sort(key=lambda value: (value["date"], value["kind"]), reverse=True)
    return entries


def parse_date_filters(values: list[str] | None) -> list[str]:
    dates = []
    for raw in values or []:
        for value in str(raw).split(","):
            date = value.strip()
            if not date:
                continue
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError as exc:
                raise SystemExit(f"Invalid --date value {date!r}; expected YYYY-MM-DD.") from exc
            dates.append(date)
    return sorted(set(dates), reverse=True)


def load_existing_digest_index(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def merge_targeted_digest_entries(
    existing_index: dict[str, Any],
    updated_entries: list[dict[str, Any]],
    requested_keys: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    update_map = {
        (entry.get("kind"), entry.get("date")): entry
        for entry in updated_entries
    }
    merged: list[dict[str, Any]] = []
    seen = set()
    for item in existing_index.get("items") or []:
        if not isinstance(item, dict):
            continue
        key = (item.get("kind"), item.get("date"))
        if requested_keys is not None and key in requested_keys and key not in update_map:
            continue
        if key in update_map:
            merged.append({**item, **update_map[key]})
        else:
            merged.append(item)
        seen.add(key)
    for key, entry in update_map.items():
        if key not in seen:
            merged.append(entry)
    merged.sort(key=lambda value: (str(value.get("date") or ""), str(value.get("kind") or "")), reverse=True)
    return merged


def preserve_existing_detail_if_unchanged(path: Path, daily: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return daily
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return daily
    if detail_without_sync_time(previous) == detail_without_sync_time(daily):
        return previous
    return daily


def apply_existing_detail_metadata(entry: dict[str, Any], path: Path) -> None:
    if not path.exists():
        return
    try:
        detail = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if detail.get("kind") != entry.get("kind") or detail.get("date") != entry.get("date"):
        return
    for key in ("item_count", "section_count", "original_item_count", "filtered_count", "filter_summary"):
        if key in detail:
            entry[key] = detail[key]


def detail_without_sync_time(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {
            key: detail_without_sync_time(value)
            for key, value in payload.items()
            if key != "synced_at"
        }
    if isinstance(payload, list):
        return [detail_without_sync_time(value) for value in payload]
    return payload


def digest_kind_and_date(filename: str) -> tuple[str, str] | tuple[None, None]:
    ai_match = re.fullmatch(r"(\d{8})-AI日报\.html", filename)
    if ai_match:
        raw = ai_match.group(1)
        return "ai", f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    tg_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-tg-digest\.html", filename)
    if tg_match:
        return "tg", tg_match.group(1)
    return None, None


def details_to_sync(
    entries: list[dict[str, Any]],
    detail_days: int,
    requested_kinds: list[str] | None = None,
    requested_dates: list[str] | None = None,
) -> list[dict[str, Any]]:
    kind_set = set(requested_kinds or KIND_LABELS)
    if requested_dates:
        date_set = set(requested_dates)
        result = [
            entry
            for entry in entries
            if entry["kind"] in kind_set and entry["date"] in date_set
        ]
        if requested_kinds:
            found = {(entry["kind"], entry["date"]) for entry in result}
            missing = [
                f"{kind}:{date}"
                for date in requested_dates
                for kind in requested_kinds
                if (kind, date) not in found
            ]
        else:
            found_dates = {entry["date"] for entry in result}
            missing = [date for date in requested_dates if date not in found_dates]
        if missing:
            raise SystemExit(f"Requested digest(s) not found in Diting search index: {', '.join(missing)}")
        return result

    result = []
    for kind in KIND_LABELS:
        if kind not in kind_set:
            continue
        kind_entries = [entry for entry in entries if entry["kind"] == kind]
        result.extend(kind_entries[: max(1, detail_days)])
    return result


def digest_counts_from_body(body: str, kind: str) -> tuple[int, int]:
    compact = compact_text(body)
    item_match = re.search(r"(\d+)\s*条内容", compact)
    if kind == "ai":
        section_match = re.search(r"(\d+)\s*个板块", compact)
    else:
        section_match = re.search(r"(\d+)\s*个频道", compact)
    item_count = int(item_match.group(1)) if item_match else 0
    section_count = int(section_match.group(1)) if section_match else 0
    return item_count, section_count


def build_daily_detail(entry: dict[str, Any], base_url: str, source_dir: Path | None, generated_at: str) -> dict[str, Any]:
    html_text = read_page(entry["file"], base_url, source_dir)
    parser = DigestPageParser(entry["kind"])
    parser.feed(html_text)
    parser.finish_open_blocks()
    sections = parser.sections
    structured_payload = load_structured_tg_payload(entry, base_url, source_dir) if entry["kind"] == "tg" else None
    if structured_payload:
        sections = merge_structured_tg_media(sections, structured_payload, base_url)
        if not sections:
            sections = structured_tg_sections(structured_payload, base_url)
    original_item_count = sum(len(section.get("items") or []) for section in sections)
    sections, filter_summary = filter_digest_sections(entry["kind"], sections)
    item_count = sum(len(section.get("items") or []) for section in sections)
    section_count = len(sections)
    payload = {
        "kind": entry["kind"],
        "kind_label": KIND_LABELS[entry["kind"]],
        "date": entry["date"],
        "file": entry["file"],
        "title": parser.hero_title or KIND_LABELS[entry["kind"]],
        "hero_date": update_hero_item_count(parser.hero_date, item_count),
        "source_url": entry["source_url"],
        "synced_at": generated_at,
        "original_item_count": original_item_count,
        "filtered_count": max(0, original_item_count - item_count),
        "filter_summary": filter_summary,
        "item_count": item_count,
        "section_count": section_count,
        "sections": sections,
    }
    if structured_payload:
        payload["has_json"] = True
        payload["json_url"] = entry.get("json_url") or inferred_tg_json_filename(entry["file"])
        if structured_payload.get("media_summary"):
            payload["source_media_summary"] = structured_payload["media_summary"]
        payload["media_summary"] = digest_media_summary(sections)
    return sanitize_payload(payload)


def load_structured_tg_payload(entry: dict[str, Any], base_url: str, source_dir: Path | None) -> dict[str, Any] | None:
    json_filename = structured_tg_json_filename(entry)
    if not json_filename:
        return None
    text = read_optional_page(json_filename, base_url, source_dir)
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "tg":
        return None
    return payload


def structured_tg_json_filename(entry: dict[str, Any]) -> str:
    explicit = str(entry.get("json_url") or "").strip()
    if explicit:
        return safe_relative_path(explicit)
    if entry.get("kind") != "tg":
        return ""
    if entry.get("has_json") or str(entry.get("date") or "") >= STRUCTURED_TG_JSON_START_DATE:
        return inferred_tg_json_filename(str(entry.get("file") or ""))
    return ""


def inferred_tg_json_filename(filename: str) -> str:
    return re.sub(r"\.html$", ".json", filename or "")


def merge_structured_tg_media(
    sections: list[dict[str, Any]],
    structured_payload: dict[str, Any],
    base_url: str,
) -> list[dict[str, Any]]:
    media_lookup = structured_tg_media_lookup(structured_payload, base_url)
    if not media_lookup:
        return sections
    merged_sections: list[dict[str, Any]] = []
    for section in sections:
        merged_items = []
        for item in section.get("items") or []:
            match = first_structured_match(item, media_lookup)
            if match:
                media = match.get("media") or []
                if media:
                    item = {**item, "media": media}
                for key in ("id", "message_id"):
                    if match.get(key) and not item.get(key):
                        item[key] = match[key]
                for key in ("channel_name", "channel_url"):
                    if match.get(key):
                        item[key] = match[key]
                if match.get("summary"):
                    item["summary"] = match["summary"]
                for key in ("reply_count", "replies_fetched", "replies_visible", "replies_filtered"):
                    if key in match:
                        item[key] = match[key]
                if "replies" in match:
                    item["replies"] = match.get("replies") or []
            merged_items.append(item)
        merged_sections.append({**section, "items": merged_items})
    return merged_sections


def structured_tg_media_lookup(structured_payload: dict[str, Any], base_url: str) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    for section in structured_payload.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            normalized = structured_tg_item(item, base_url)
            for key in structured_tg_item_keys(normalized):
                lookup.setdefault(key, normalized)
    return lookup


def first_structured_match(item: dict[str, Any], lookup: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    for key in structured_tg_item_keys(item):
        if key in lookup:
            return lookup[key]
    return None


def structured_tg_item_keys(item: dict[str, Any]) -> list[str]:
    keys = []
    item_id = compact_text(str(item.get("id") or ""))
    if item_id:
        keys.append(f"id:{item_id}")
    url = normalized_tg_url(str(item.get("url") or ""))
    if url:
        keys.append(f"url:{url}")
    message_id = compact_text(str(item.get("message_id") or ""))
    channel = compact_text(str(item.get("channel") or "")).lstrip("@")
    if channel and message_id:
        keys.append(f"id:{channel}-{message_id}")
    return keys


def normalized_tg_url(value: str) -> str:
    url = clean_url(value)
    if not url:
        return ""
    return url.rstrip("/")


def structured_tg_sections(structured_payload: dict[str, Any], base_url: str) -> list[dict[str, Any]]:
    sections = []
    for section in structured_payload.get("sections") or []:
        if not isinstance(section, dict):
            continue
        items = [
            structured_tg_item(item, base_url)
            for item in section.get("items") or []
            if isinstance(item, dict)
        ]
        items = [item for item in items if item.get("title") or item.get("summary")]
        if items:
            sections.append({
                "title": compact_text(str(section.get("title") or "TG 频道精选")),
                "count_label": compact_text(str(section.get("count_label") or f"{len(items)} 条")),
                "items": items,
            })
    return sections


def structured_tg_item(item: dict[str, Any], base_url: str) -> dict[str, Any]:
    url = clean_url(str(item.get("url") or ""))
    replies = normalize_tg_replies(item.get("replies") or [], base_url, url)
    visible_replies = filter_tg_replies(replies)
    title = compact_text(clean_tg_markdown_links(strip_tg_channel_recommendations(str(item.get("title") or ""))))
    summary = multiline_text(clean_tg_markdown_links(strip_tg_channel_recommendations(str(item.get("summary") or ""))))
    result = {
        "id": compact_text(str(item.get("id") or "")),
        "title": title,
        "summary": strip_repeated_tg_title(title, summary),
        "channel": compact_text(str(item.get("channel") or "")),
        "channel_name": compact_text(str(item.get("channel_name") or "")),
        "channel_url": clean_url(str(item.get("channel_url") or "")),
        "time": compact_text(str(item.get("time") or "")),
        "url": url,
        "message_id": compact_text(str(item.get("message_id") or "")),
        "media": normalize_tg_media_items(item.get("media") or [], base_url, url),
        "links": [{"href": url, "label": "查看原文"}] if url else [],
    }
    if "reply_count" in item:
        result["reply_count"] = nonnegative_int(item.get("reply_count"))
    if "replies_fetched" in item:
        result["replies_fetched"] = nonnegative_int(item.get("replies_fetched"))
    if "replies" in item:
        result["replies"] = visible_replies
        result["replies_visible"] = len(visible_replies)
        result["replies_filtered"] = max(0, len(replies) - len(visible_replies))
    return {key: value for key, value in result.items() if value not in ("", [], None)}


def normalize_tg_replies(replies: Any, base_url: str, fallback_url: str) -> list[dict[str, Any]]:
    if not isinstance(replies, list):
        return []
    normalized: list[dict[str, Any]] = []
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        media = normalize_tg_media_items(reply.get("media") or [], base_url, fallback_url)
        item: dict[str, Any] = {
            "id": compact_text(str(reply.get("id") or "")),
            "text": multiline_text(clean_tg_markdown_links(strip_tg_channel_recommendations(str(reply.get("text") or "")))),
            "time": compact_text(str(reply.get("time") or "")),
            "sender_name": compact_text(str(reply.get("sender_name") or "")),
            "media": media,
        }
        sender_id = reply.get("sender_id")
        if isinstance(sender_id, (int, float)) or (isinstance(sender_id, str) and sender_id.strip()):
            item["sender_id"] = sender_id
        normalized.append({key: value for key, value in item.items() if value not in ("", [], None)})
    return normalized


def filter_tg_replies(replies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [reply for reply in replies if not tg_reply_filter_reason(reply)]


def tg_reply_filter_reason(reply: dict[str, Any]) -> str | None:
    text = compact_text(str(reply.get("text") or ""))
    sender = compact_text(str(reply.get("sender_name") or ""))
    media = reply.get("media") or []
    return tg_reply_policy_reason(text, sender, bool(media))


def normalize_tg_media_items(media_items: Any, base_url: str, fallback_url: str) -> list[dict[str, Any]]:
    if not isinstance(media_items, list):
        return []
    normalized = []
    for media in media_items:
        if not isinstance(media, dict):
            continue
        media_type = compact_text(str(media.get("type") or "image")).lower()
        item: dict[str, Any] = {
            "type": "video" if media_type in {"video", "gif", "animation"} else "image",
            "publish_status": compact_text(str(media.get("publish_status") or "")),
        }
        for key in ("url", "thumb_url", "poster_url", "fallback_url"):
            value = compact_text(str(media.get(key) or ""))
            if value:
                item[key] = resolve_dt_asset_url(value, base_url)
        if item["type"] == "video" and not item.get("fallback_url") and fallback_url:
            item["fallback_url"] = fallback_url
        for key in ("width", "height", "duration", "size_bytes"):
            value = media.get(key)
            if isinstance(value, (int, float)) and value >= 0:
                item[key] = value
        if is_empty_published_media(item):
            continue
        if "has_audio" in media:
            item["has_audio"] = bool(media.get("has_audio"))
        error = compact_text(str(media.get("error") or ""))
        if error:
            item["error"] = error
        normalized.append(item)
    return normalized


def is_empty_published_media(item: dict[str, Any]) -> bool:
    status = compact_text(str(item.get("publish_status") or "")).lower()
    size_bytes = item.get("size_bytes")
    return status == "published" and item.get("url") and isinstance(size_bytes, (int, float)) and size_bytes <= 0


def resolve_dt_asset_url(value: str, base_url: str) -> str:
    raw = compact_text(value)
    if not raw or raw.startswith("data:"):
        return ""
    if re.match(r"^https?://", raw, flags=re.IGNORECASE):
        return raw
    relative = safe_relative_path(raw)
    return urllib.parse.urljoin(f"{base_url.rstrip('/')}/", relative)


def safe_relative_path(value: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if re.match(r"^[a-z][a-z0-9+.-]*:", raw, flags=re.IGNORECASE):
        raise ValueError(f"Absolute URL is not a relative path: {raw}")
    parts = [part for part in raw.lstrip("/").split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"Unsafe relative path: {raw}")
    return "/".join(parts)


def digest_media_summary(sections: list[dict[str, Any]]) -> dict[str, int]:
    summary = {
        "image_count": 0,
        "video_count": 0,
        "published_video_count": 0,
        "poster_only_video_count": 0,
        "failed_count": 0,
    }
    for section in sections:
        for item in section.get("items") or []:
            for media in item.get("media") or []:
                media_type = str(media.get("type") or "").lower()
                status = str(media.get("publish_status") or "").lower()
                if status == "failed":
                    summary["failed_count"] += 1
                if media_type == "video":
                    summary["video_count"] += 1
                    if status == "published":
                        summary["published_video_count"] += 1
                    elif status == "poster_only":
                        summary["poster_only_video_count"] += 1
                elif media_type == "image":
                    summary["image_count"] += 1
    return summary


def filter_digest_sections(kind: str, sections: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if kind != "tg":
        return sections, []

    reason_counts: dict[str, int] = {}
    filtered_sections: list[dict[str, Any]] = []
    for section in sections:
        kept_items = []
        for item in section.get("items") or []:
            reason = tg_item_filter_reason(item)
            if reason:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
                continue
            kept_items.append(item)
        if kept_items:
            filtered_sections.append({
                **section,
                "count_label": f"{len(kept_items)} 条",
                "items": kept_items,
            })

    summary = [
        {
            "reason": reason,
            "label": TG_FILTER_REASON_LABELS[reason],
            "count": reason_counts[reason],
        }
        for reason in TG_FILTER_REASON_LABELS
        if reason_counts.get(reason)
    ]
    return filtered_sections, summary


def tg_item_filter_reason(item: dict[str, Any]) -> str | None:
    title = compact_text(str(item.get("title") or ""))
    summary = compact_text(str(item.get("summary") or ""))
    extra_text = " ".join(digest_item_text_parts(item)[2:])
    return tg_item_policy_reason(title, summary, extra_text)


def digest_item_text_parts(item: dict[str, Any]) -> list[str]:
    parts = [
        str(item.get("title") or ""),
        str(item.get("summary") or ""),
        str(item.get("source") or ""),
        str(item.get("channel") or ""),
    ]
    for link in item.get("links") or []:
        if isinstance(link, dict):
            parts.append(str(link.get("label") or ""))
    return parts


def update_hero_item_count(hero_date: str, item_count: int) -> str:
    if not hero_date:
        return hero_date
    return re.sub(r"\d+\s*条内容", f"{item_count} 条内容", hero_date)


class DigestPageParser(HTMLParser):
    def __init__(self, kind: str) -> None:
        super().__init__(convert_charrefs=True)
        self.kind = kind
        self.stack: list[dict[str, Any]] = []
        self.hero_title = ""
        self.hero_date = ""
        self.sections: list[dict[str, Any]] = []
        self.current_section: dict[str, Any] | None = None
        self.current_card: dict[str, Any] | None = None
        self.card_links: list[dict[str, str]] = []
        self.current_link: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = {key: value or "" for key, value in attrs}
        classes = set(attrs_dict.get("class", "").split())
        frame = {"tag": tag, "classes": classes, "attrs": attrs_dict}
        self.stack.append(frame)

        if tag == "div" and "section" in classes:
            if self.current_card is not None and self.current_section is not None:
                self.finish_current_card()
            if self.current_section is not None:
                self.finish_current_section()
            self.current_section = {"title": "", "count_label": "", "items": []}
        elif tag == "div" and "card" in classes:
            if self.current_card is not None and self.current_section is not None:
                self.finish_current_card()
            self.current_card = {
                "title": "",
                "summary": "",
                "source": "",
                "channel": "",
                "time": "",
                "url": "",
                "links": [],
            }
            self.card_links = []
        elif tag == "a" and self.current_card is not None:
            href = attrs_dict.get("href", "").strip()
            if href:
                if self.has_class("card-title") and not self.current_card.get("url"):
                    self.current_card["url"] = clean_url(href)
                if self.kind == "tg" and self.has_class("channel-links"):
                    return
                self.current_link = {"href": clean_url(href), "label": ""}
                self.card_links.append(self.current_link)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack:
            return
        frame = None
        while self.stack:
            candidate = self.stack.pop()
            if candidate.get("tag") == tag:
                frame = candidate
                break
        if frame is None:
            return
        classes = frame.get("classes", set())
        if tag == "a" and self.current_link is not None:
            if not self.current_link.get("label") and self.current_link in self.card_links:
                self.card_links.remove(self.current_link)
            self.current_link = None
        elif tag == "div" and "card" in classes and self.current_card is not None and self.current_section is not None:
            self.finish_current_card()
        elif tag == "div" and "section" in classes and self.current_section is not None:
            self.finish_current_section()

    def handle_data(self, data: str) -> None:
        text = html.unescape(data or "")
        if not text.strip():
            return
        if self.current_link is not None:
            self.current_link["label"] = compact_text(f"{self.current_link.get('label', '')} {text}")
        if self.has_class("hero-title"):
            self.hero_title = compact_text(f"{self.hero_title} {text}")
        elif self.has_class("hero-date"):
            self.hero_date = compact_text(f"{self.hero_date} {text}")
        elif self.current_section is not None and self.has_class("section-title"):
            self.current_section["title"] = compact_text(f"{self.current_section.get('title', '')} {text}")
        elif self.current_section is not None and self.has_class("section-count"):
            self.current_section["count_label"] = compact_text(f"{self.current_section.get('count_label', '')} {text}")
        elif self.current_card is not None and self.has_class("card-title"):
            self.current_card["title"] = f"{self.current_card.get('title', '')} {text}"
        elif self.current_card is not None and self.has_class("card-summary"):
            self.current_card["summary"] = f"{self.current_card.get('summary', '')} {text}"
        elif self.current_card is not None and self.has_class("source-tag"):
            self.current_card["source"] = f"{self.current_card.get('source', '')} {text}"
        elif self.current_card is not None and self.has_class("source-text"):
            self.current_card["source"] = f"{self.current_card.get('source', '')} {text}"
        elif self.current_card is not None and self.has_class("channel-tag"):
            self.current_card["channel"] = compact_text(f"{self.current_card.get('channel', '')} {text}")
        elif self.current_card is not None and self.has_class("time-tag"):
            self.current_card["time"] = compact_text(f"{self.current_card.get('time', '')} {text}")

    def has_class(self, class_name: str) -> bool:
        return any(class_name in frame.get("classes", set()) for frame in self.stack)

    def finish_open_blocks(self) -> None:
        if self.current_card is not None and self.current_section is not None:
            self.finish_current_card()
        if self.current_section is not None:
            self.finish_current_section()

    def finish_current_card(self) -> None:
        if self.current_card is None or self.current_section is None:
            return
        self.current_card["summary"] = compact_text(self.current_card.get("summary", ""))
        self.current_card["title"] = compact_text(self.current_card.get("title", ""))
        if self.kind == "tg":
            self.current_card["summary"] = strip_repeated_tg_title(
                self.current_card["title"],
                self.current_card["summary"],
            )
        self.current_card["source"] = compact_text(self.current_card.get("source", ""))
        if self.card_links:
            self.current_card["links"] = [
                link for link in dedupe_links(self.card_links)
                if link.get("href") and link.get("label")
            ][:8]
        if not self.current_card.get("url") and self.current_card.get("links"):
            self.current_card["url"] = self.current_card["links"][0]["href"]
        self.current_card = {key: value for key, value in self.current_card.items() if value}
        if self.current_card.get("title") or self.current_card.get("summary"):
            self.current_section["items"].append(self.current_card)
        self.current_card = None
        self.card_links = []
        self.current_link = None

    def finish_current_section(self) -> None:
        if self.current_section is None:
            return
        self.current_section["title"] = compact_text(self.current_section.get("title", "")) or "日报内容"
        if self.current_section["items"]:
            self.sections.append(self.current_section)
        self.current_section = None


def clean_url(url: str) -> str:
    return url.strip().rstrip(")")


def dedupe_links(links: list[dict[str, str]]) -> list[dict[str, str]]:
    seen = set()
    result = []
    for link in links:
        href = link.get("href", "")
        label = compact_text(link.get("label", ""))
        key = (href, label)
        if not href or key in seen:
            continue
        seen.add(key)
        result.append({"href": href, "label": label or href})
    return result


def compact_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def multiline_text(value: str) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def strip_repeated_tg_title(title: str, summary: str) -> str:
    clean_title = compact_text(title)
    body = multiline_text(summary)
    if not clean_title or not body:
        return body
    lines = body.split("\n")
    first_index = next((index for index, line in enumerate(lines) if compact_text(line)), -1)
    if first_index < 0:
        return body
    if not same_compact_text(lines[first_index], clean_title):
        return body
    del lines[first_index]
    return "\n".join(lines).lstrip("\n").strip()


def same_compact_text(left: str, right: str) -> bool:
    def normalize(value: str) -> str:
        return re.sub(r"[，。,.!?！？:：；;\s]+", "", value or "").lower()

    lhs = normalize(left)
    rhs = normalize(right)
    return bool(lhs and rhs and lhs == rhs)


def nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def strip_tg_channel_recommendations(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    lines = [
        line
        for line in text.splitlines()
        if not TG_TRAILING_CHANNEL_HANDLE_RE.fullmatch(line.strip())
    ]
    while lines:
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            break
        tail = lines[-1].strip()
        if (
            TG_STANDALONE_SEPARATOR_RE.fullmatch(tail)
            or TG_TRAILING_CHANNEL_HANDLE_RE.fullmatch(tail)
            or is_tg_channel_recommendation_line(tail)
        ):
            lines.pop()
            continue
        break
    return "\n".join(lines).strip()


def is_tg_channel_recommendation_line(line: str) -> bool:
    if compact_text(line) in TG_RECOMMENDATION_LABELS:
        return True
    matches = list(TG_MARKDOWN_LINK_RE.finditer(line or ""))
    channel_links = [
        match
        for match in matches
        if re.match(r"^https?://t\.me/[^)\s]+$", match.group(2), flags=re.IGNORECASE)
    ]
    if len(channel_links) < 2:
        return False
    remainder = TG_MARKDOWN_LINK_RE.sub("", line)
    if re.search(r"[A-Za-z0-9\u3400-\u9fff]", remainder):
        return False
    return any(compact_text(match.group(1)) in TG_RECOMMENDATION_LABELS for match in channel_links)


def clean_tg_markdown_links(value: str) -> str:
    def replace_link(match: re.Match[str]) -> str:
        label = compact_text(match.group(1))
        href = clean_url(match.group(2))
        if not href:
            return ""
        if re.match(r"^https?://t\.me/[^)\s]+$", href, flags=re.IGNORECASE) and label in TG_RECOMMENDATION_LABELS:
            return ""
        return label or href

    return TG_MARKDOWN_LINK_RE.sub(replace_link, str(value or "")).strip()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def redact_sensitive_text(value: str) -> str:
    result = value
    for pattern in SENSITIVE_TEXT_PATTERNS:
        result = pattern.sub("[redacted]", result)
    return result


def sanitize_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: sanitize_payload(child) for key, child in value.items()}
    if isinstance(value, list):
        return [sanitize_payload(child) for child in value]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


def build_digest_index(entries: list[dict[str, Any]], generated_at: str, base_url: str, detail_days: int) -> dict[str, Any]:
    counts = {kind: sum(1 for entry in entries if entry["kind"] == kind) for kind in KIND_LABELS}
    latest = {
        kind: next((entry["date"] for entry in entries if entry["kind"] == kind), "")
        for kind in KIND_LABELS
    }
    latest_date = max([date for date in latest.values() if date] or [""])
    return {
        "generated_at": generated_at,
        "generated_at_label": beijing_label_from_iso(generated_at),
        "source": "codew1028/dt",
        "source_base_url": base_url,
        "detail_days": detail_days,
        "latest": latest,
        "latest_date": latest_date,
        "counts": counts,
        "items": [compact_digest_index_entry(entry) for entry in entries],
    }


def build_diting_search_indexes(target: Path, entries: list[dict[str, Any]], generated_at: str) -> None:
    for kind in KIND_LABELS:
        kind_dir = target / "search" / kind
        kind_dir.mkdir(parents=True, exist_ok=True)
        dates = sorted(
            {
                str(entry.get("date") or "")
                for entry in entries
                if entry.get("kind") == kind and entry.get("detail_available") and entry.get("date")
            },
            reverse=True,
        )
        records: list[dict[str, Any]] = []
        for date_text in dates:
            daily_path = target / "daily" / kind / f"{date_text}.json"
            if not daily_path.exists():
                continue
            try:
                daily = json.loads(daily_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            records.extend(build_diting_search_records(kind, date_text, daily))

        groups: list[tuple[str, list[dict[str, Any]]]] = []
        for record in records:
            week = search_week_start(record["date"])
            if not groups or groups[-1][0] != week:
                groups.append((week, []))
            groups[-1][1].append(record)

        shards: list[dict[str, Any]] = []
        written_files: set[str] = set()
        for week, week_records in groups:
            for part, start in enumerate(range(0, len(week_records), SEARCH_SHARD_MAX_ITEMS), start=1):
                chunk = week_records[start:start + SEARCH_SHARD_MAX_ITEMS]
                shard_id = f"{week}-{part:02d}"
                filename = f"{shard_id}.json"
                write_json(
                    str(kind_dir / filename),
                    {
                        "schema_version": SEARCH_INDEX_SCHEMA_VERSION,
                        "kind": kind,
                        "shard_id": shard_id,
                        "week_start": week,
                        "generated_at": generated_at,
                        "items": chunk,
                    },
                )
                written_files.add(filename)
                shards.append(
                    {
                        "id": shard_id,
                        "path": f"dashboard-data/dt-digests/search/{kind}/{filename}",
                        "start_date": min(record["date"] for record in chunk),
                        "end_date": max(record["date"] for record in chunk),
                        "item_count": len(chunk),
                        "date_count": len({record["date"] for record in chunk}),
                    }
                )

        for stale in kind_dir.glob("*.json"):
            if stale.name != "manifest.json" and stale.name not in written_files:
                stale.unlink()

        manifest = {
            "schema_version": SEARCH_INDEX_SCHEMA_VERSION,
            "kind": kind,
            "generated_at": generated_at,
            "latest_date": max((record["date"] for record in records), default=""),
            "total_items": len(records),
            "total_dates": len({record["date"] for record in records}),
            "facets": {
                "sections": sorted({record["section"] for record in records if record["section"]}) if kind == "ai" else [],
                "channels": sorted({record["source"] for record in records if record["source"]}) if kind == "tg" else [],
            },
            "shards": shards,
        }
        write_json(str(kind_dir / "manifest.json"), manifest)


def build_diting_search_records(kind: str, date_text: str, daily: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    flat_index = 0
    for section in daily.get("sections") or []:
        section_title = " ".join(str(section.get("title") or "日报内容").split()).strip()
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            summary = str(item.get("summary") or "").strip()
            records.append(
                {
                    "ref": f"{kind}:{date_text}:{flat_index}",
                    "date": date_text,
                    "section": section_title,
                    "source": search_item_source(kind, item),
                    "channel": " ".join(str(item.get("channel") or "").split()).strip(),
                    "time": " ".join(str(item.get("time") or "").split()).strip(),
                    "title": title,
                    "summary": summary,
                    "links": search_item_links(item),
                }
            )
            flat_index += 1
    return records


def search_item_source(kind: str, item: dict[str, Any]) -> str:
    if kind == "tg":
        raw = item.get("channel_name") or item.get("channelName") or item.get("channel") or item.get("source") or ""
    else:
        raw = item.get("source") or item.get("channel") or ""
    return " ".join(str(raw).split()).strip()


def search_item_links(item: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for link in item.get("links") or []:
        if isinstance(link, dict):
            value = " ".join(str(part or "").strip() for part in (link.get("label"), link.get("href")) if part).strip()
        else:
            value = str(link or "").strip()
        if value:
            values.append(value)
    return values


def search_week_start(date_text: str) -> str:
    try:
        parsed = datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError:
        return date_text[:7] or "unknown"
    return (parsed - timedelta(days=parsed.weekday())).isoformat()
    latest_date = max([date for date in latest.values() if date] or [""])
    return {
        "generated_at": generated_at,
        "generated_at_label": beijing_label_from_iso(generated_at),
        "source": "codew1028/dt",
        "source_base_url": base_url,
        "detail_days": detail_days,
        "latest": latest,
        "latest_date": latest_date,
        "counts": counts,
        "items": [compact_digest_index_entry(entry) for entry in entries],
    }


def compact_digest_index_entry(entry: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = (
        "kind",
        "date",
        "item_count",
        "section_count",
        "detail_path",
        "detail_available",
        "original_item_count",
        "filtered_count",
    )
    return {key: entry[key] for key in allowed_keys if key in entry}


def beijing_label_from_iso(value: str) -> str:
    raw = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(raw).astimezone(ZoneInfo("Asia/Shanghai"))
    return dt.strftime("%Y-%m-%d %H:%M BJT")


def update_data_bundle(output_dir: Path) -> None:
    bundle_path = output_dir.parent / "dashboard-data-bundle.js"
    write_data_bundle(bundle_path, {})


def shared_asset_rebuild_deferred() -> bool:
    return str(os.getenv("BRAND_RADAR_DEFER_SHARED_ASSETS") or "").strip().lower() in {"1", "true", "yes", "on"}


def bundled_diting_detail_paths(index_path: Path) -> set[str]:
    if not index_path.exists():
        return set()
    index = json.loads(index_path.read_text(encoding="utf-8"))
    allowed: set[str] = set()
    for kind in KIND_LABELS:
        kind_items = [
            item for item in index.get("items", [])
            if item.get("kind") == kind and item.get("detail_available") and item.get("detail_path")
        ]
        kind_items.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
        for item in kind_items[:DEFAULT_BUNDLE_DETAIL_DAYS]:
            allowed.add(str(item["detail_path"]))
    return allowed


def load_bundle(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8").strip()
    prefix = "window.__DASHBOARD_DATA__ = "
    if not text.startswith(prefix):
        return {}
    payload = text[len(prefix):]
    if payload.endswith(";"):
        payload = payload[:-1]
    return json.loads(payload)


if __name__ == "__main__":
    main()
