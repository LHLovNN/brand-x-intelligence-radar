#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.pipeline.content_policy import (
    context_noise_reason,
    platform_noise_reason,
    tg_item_policy_reason,
    tg_reply_policy_reason,
)

DATA = ROOT / "public" / "dashboard-data"
CHINESE_RE = re.compile(r"[\u3400-\u9fff]")
URL_RE = re.compile(r"https?://\S+|t\.co/\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"@[A-Za-z0-9_]{1,20}")
TEXT_SIGNAL_RE = re.compile(r"[A-Za-z0-9\u3400-\u9fff]")
TRAILING_TG_CHANNEL_HANDLE_RE = re.compile(r"(?m)^@[A-Za-z0-9_]{3,32}\s*$")
PLATFORM_ALLOWED_TAGS = {
    "账号冷启动",
    "爆文与内容结构",
    "流量机制",
    "风控对抗",
    "平台规则",
    "矩阵",
    "变现",
    "私域引流",
    "案例复盘",
    "小红书方法论",
    "逆向与改机",
}
BUNDLE_MAX_BYTES = 20_000


def load(path: Path):
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def fail(message: str) -> None:
    print(f"FAIL: {message}")
    sys.exit(1)


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        fail(message)


def walk_objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_objects(child)


def needs_context_translation(text: str) -> bool:
    if not text or CHINESE_RE.search(text):
        return False
    compact = URL_RE.sub("", text)
    compact = MENTION_RE.sub("", compact)
    return bool(TEXT_SIGNAL_RE.search(compact))


def verify_conversation_contexts(payload, label: str) -> None:
    for obj in walk_objects(payload):
        context = obj.get("conversation_context")
        if not isinstance(context, dict):
            continue
        posts = context.get("posts") or []
        detail_path = str(context.get("detail_path") or "")
        if not posts and detail_path:
            detail = load_public_lazy_payload(detail_path, f"{label} conversation context")
            posts = detail.get("posts") or []
            context = {**context, **detail, "detail_path": detail_path}
        if not posts:
            continue
        anchor = context.get("anchor_post_id") or obj.get("post_id") or "unknown"
        assert_true(len(posts) > 1, f"{label}:{anchor} conversation context should include neighboring posts")
        summary = str(context.get("summary_zh") or "")
        assert_true(len(summary) <= 200, f"{label}:{anchor} conversation context summary exceeds 200 chars")
        root_anchor_handle = ""
        obj_post_id = str(obj.get("post_id") or "")
        obj_conversation_id = str(obj.get("conversation_id") or "")
        obj_created_at = str(obj.get("created_at") or "")
        if obj_post_id and obj_conversation_id == obj_post_id:
            root_anchor_handle = str(obj.get("author_handle") or "").strip().lstrip("@").lower()
        for post in posts:
            text = str(post.get("text") or post.get("original_text") or "")
            translation = str(post.get("translation_zh") or "")
            post_id = post.get("post_id") or "unknown"
            post_handle = str(post.get("author_handle") or "").strip().lstrip("@").lower()
            post_created_at = str(post.get("created_at") or "")
            if root_anchor_handle and str(post_id) != obj_post_id and post_handle != root_anchor_handle:
                is_later_context_post = bool(obj_created_at and post_created_at and post_created_at >= obj_created_at)
                assert_true(
                    text.strip().lower().startswith(f"@{root_anchor_handle}") or is_later_context_post,
                    f"{label}:{anchor}:{post_id} root context contains unrelated non-reply post",
                )
            assert_true(
                context_noise_reason(post) is None,
                f"{label}:{anchor}:{post_id} context violates centralized content policy",
            )
            assert_true(translation.strip(), f"{label}:{anchor}:{post_id} missing context translation")
            if needs_context_translation(text):
                assert_true(
                    bool(CHINESE_RE.search(translation)),
                    f"{label}:{anchor}:{post_id} context translation should be Chinese",
                )


def contextual_ids(item):
    ids = set()
    conversation_id = str(item.get("conversation_id") or "").strip()
    if conversation_id:
        ids.add(f"conversation:{conversation_id}")
    post_id = str(item.get("post_id") or item.get("id") or "").strip()
    if post_id:
        ids.add(f"post:{post_id}")
    context = item.get("conversation_context")
    if isinstance(context, dict):
        anchor_id = str(context.get("anchor_post_id") or "").strip()
        if anchor_id:
            ids.add(f"post:{anchor_id}")
        for post in context.get("posts") or []:
            if isinstance(post, dict) and post.get("post_id"):
                ids.add(f"post:{post['post_id']}")
    return ids


def verify_no_contextual_duplicate_items(items, label: str) -> None:
    groups = []
    for item in items or []:
        ids = contextual_ids(item)
        if not ids:
            continue
        for group in groups:
            if ids & group["ids"]:
                fail(f"{label}: duplicate collected items share the same context window")
        groups.append({"ids": ids})


def verify_platform_trends() -> None:
    latest_path = DATA / "platform-trends" / "xiaohongshu" / "latest.json"
    index_path = DATA / "platform-trends" / "xiaohongshu" / "index.json"
    if not latest_path.exists() and not index_path.exists():
        return
    assert_true(latest_path.exists(), "platform trends latest should exist when index exists")
    assert_true(index_path.exists(), "platform trends index should exist when latest exists")
    latest = load(latest_path)
    index = load(index_path)
    items = latest.get("items") or []
    collection_status = latest.get("collection_status", {})
    max_items = collection_status.get("max_items")
    min_views = int(collection_status.get("min_views", 500) or 0)
    min_likes = int(collection_status.get("min_likes", 10) or 0)
    if max_items:
        assert_true(len(items) <= max_items, "platform trends should not exceed daily max items")
    times = [str(item.get("created_at") or "") for item in items]
    assert_true(times == sorted(times, reverse=True), "platform trends should be sorted by publish time desc")
    assert_true(index.get("latest_date") == latest.get("date"), "platform trends latest date mismatch")
    if items:
        verify_no_contextual_duplicate_items(items, "platform-trends/xiaohongshu/latest")
        for item in items:
            verify_platform_item_quality(item, "platform-trends/xiaohongshu/latest")
            assert_true(item.get("translation_zh"), "platform trend item should include Chinese display text")
            assert_true(
                str(item.get("topic") or "") in PLATFORM_ALLOWED_TAGS,
                f"platform trend topic should use controlled taxonomy: {item.get('topic')}",
            )
            tags = [str(tag or "") for tag in item.get("tags") or []]
            unexpected_tags = [tag for tag in tags if tag not in PLATFORM_ALLOWED_TAGS]
            assert_true(not unexpected_tags, f"platform trend tags should use controlled taxonomy: {unexpected_tags}")
            metrics = item.get("post_metrics") or item.get("metrics") or {}
            assert_true(int(metrics.get("views") or 0) >= min_views, "platform trend item should meet min views")
            assert_true(int(metrics.get("likes") or 0) >= min_likes, "platform trend item should meet min likes")
        verify_conversation_contexts(latest, "platform-trends/xiaohongshu/latest")
    daily_dir = DATA / "platform-trends" / "xiaohongshu" / "daily"
    for archive_path in daily_dir.glob("*.json"):
        archive = load(archive_path)
        for item in archive.get("items") or []:
            verify_platform_item_quality(item, f"platform-trends/xiaohongshu/{archive.get('date') or archive_path.stem}")


def verify_platform_item_quality(item, label: str) -> None:
    text = " ".join(
        str(item.get(key) or "")
        for key in ("text", "clean_text", "original_text", "translation_zh", "author_name", "author_handle", "author_bio")
    )
    assert_true(platform_noise_reason(text) is None, f"platform trend violates centralized content policy for {label}")


def verify_diting_digests() -> None:
    index_path = DATA / "dt-digests" / "index.json"
    if not index_path.exists():
        return
    index = load(index_path)
    assert_true(index.get("source") == "codew1028/dt", "diting digest source should be codew1028/dt")
    assert_true(str(index.get("source_base_url") or "").startswith("https://codew1028.github.io/dt"), "diting digest source URL mismatch")
    items = index.get("items") or []
    assert_true(items, "diting digest index should include archive items")
    for kind in ("ai", "tg"):
        latest_date = (index.get("latest") or {}).get(kind)
        assert_true(latest_date, f"diting digest latest date missing for {kind}")
        assert_true((index.get("counts") or {}).get(kind, 0) > 0, f"diting digest count missing for {kind}")
        detail_path = DATA / "dt-digests" / "daily" / kind / f"{latest_date}.json"
        assert_true(detail_path.exists(), f"diting digest latest detail missing for {kind}:{latest_date}")
        detail = load(detail_path)
        assert_true(detail.get("date") == latest_date, f"diting digest detail date mismatch for {kind}")
        sections = detail.get("sections") or []
        item_count = sum(len(section.get("items") or []) for section in sections)
        assert_true(item_count == detail.get("item_count"), f"diting digest item count mismatch for {kind}:{latest_date}")
        assert_true(item_count > 0, f"diting digest latest detail should not be empty for {kind}:{latest_date}")
        for section in sections:
            assert_true(section.get("title"), f"diting digest section title missing for {kind}:{latest_date}")
            for item in section.get("items") or []:
                assert_true(item.get("title") or item.get("summary"), f"diting digest item text missing for {kind}:{latest_date}")
                if kind == "tg":
                    verify_tg_digest_item_quality(item, f"{kind}:{latest_date}")

    verify_diting_search_indexes(index)

    for detail_path in (DATA / "dt-digests" / "daily" / "tg").glob("*.json"):
        detail = load(detail_path)
        for section in detail.get("sections") or []:
            for item in section.get("items") or []:
                verify_tg_digest_item_quality(item, f"tg:{detail.get('date') or detail_path.stem}")


def verify_diting_search_indexes(index: dict) -> None:
    root = DATA / "dt-digests" / "search"
    for kind in ("ai", "tg"):
        manifest_path = root / kind / "manifest.json"
        assert_true(manifest_path.exists(), f"diting search manifest missing for {kind}")
        manifest = load(manifest_path)
        assert_true(manifest.get("schema_version") == 1, f"diting search manifest schema mismatch for {kind}")
        assert_true(manifest.get("kind") == kind, f"diting search manifest kind mismatch for {kind}")
        shards = manifest.get("shards") or []
        total_items = 0
        total_dates: set[str] = set()
        refs: set[str] = set()
        for shard in shards:
            shard_path = ROOT / "public" / str(shard.get("path") or "")
            assert_true(shard_path.exists(), f"diting search shard missing for {kind}:{shard.get('id')}")
            payload = load(shard_path)
            assert_true(payload.get("kind") == kind, f"diting search shard kind mismatch for {kind}:{shard.get('id')}")
            items = payload.get("items") or []
            assert_true(len(items) == shard.get("item_count"), f"diting search shard count mismatch for {kind}:{shard.get('id')}")
            assert_true(items, f"diting search shard should not be empty for {kind}:{shard.get('id')}")
            shard_dates = {str(item.get("date") or "") for item in items}
            assert_true(min(shard_dates) == shard.get("start_date") and max(shard_dates) == shard.get("end_date"), f"diting search shard date range mismatch for {kind}:{shard.get('id')}")
            for record in items:
                assert_true(str(record.get("ref") or "").startswith(f"{kind}:"), f"diting search record ref missing for {kind}:{shard.get('id')}")
                assert_true(record.get("ref") not in refs, f"duplicate diting search ref: {record.get('ref')}")
                refs.add(record.get("ref"))
                assert_true(record.get("date") and record.get("section"), f"diting search record metadata missing for {kind}:{shard.get('id')}")
            total_items += len(items)
            total_dates.update(shard_dates)
        assert_true(total_items == manifest.get("total_items"), f"diting search total item mismatch for {kind}")
        assert_true(len(total_dates) == manifest.get("total_dates"), f"diting search total date mismatch for {kind}")
        expected_items = sum(
            int(entry.get("item_count") or 0)
            for entry in index.get("items") or []
            if entry.get("kind") == kind and entry.get("detail_available")
        )
        assert_true(total_items == expected_items, f"diting search index is out of sync with daily details for {kind}")


def verify_tg_digest_item_quality(item, label: str) -> None:
    text_parts = [
        str(item.get("title") or ""),
        str(item.get("summary") or ""),
        str(item.get("source") or ""),
        str(item.get("channel") or ""),
    ]
    for link in item.get("links") or []:
        if isinstance(link, dict):
            text_parts.append(str(link.get("label") or ""))
    title = str(item.get("title") or "").strip()
    summary = str(item.get("summary") or "").strip()
    assert_true(
        tg_item_policy_reason(title, summary, " ".join(text_parts[2:])) is None,
        f"diting digest violates centralized content policy for {label}",
    )
    assert_true(
        not TRAILING_TG_CHANNEL_HANDLE_RE.search(summary),
        f"diting digest contains trailing TG channel handle for {label}",
    )
    replies = item.get("replies") or []
    replies_path = str(item.get("replies_path") or "")
    if replies_path:
        reply_payload = load_public_lazy_payload(replies_path, f"{label} TG replies")
        replies = reply_payload.get("replies") or []
        assert_true(
            int(item.get("replies_visible") or 0) == len(replies),
            f"diting digest reply count mismatch for {label}",
        )
    for reply in replies:
        assert_true(
            tg_reply_policy_reason(
                str(reply.get("text") or ""),
                str(reply.get("sender_name") or ""),
                bool(reply.get("media") or []),
            ) is None,
            f"diting digest contains filtered TG reply for {label}",
        )


def main() -> None:
    latest = load(DATA / "latest.json")
    daily = load(DATA / "daily" / "latest.json")
    daily_index = load(DATA / "daily" / "index.json")
    fermentation = load(DATA / "fermentation.json")
    competitor = load(DATA / "competitor.json")
    source = load(DATA / "source-status.json")
    is_sample = source.get("status") == "sample"
    is_real_provider = not is_sample
    bundle_path = ROOT / "public" / "dashboard-data-bundle.js"
    assert_true(bundle_path.exists(), "dashboard-data-bundle.js should exist as the lightweight bootstrap")
    verify_lightweight_data_bundle(bundle_path)

    clusters = daily.get("clusters", [])
    if is_sample:
        assert_true(clusters, "sample daily clusters should not be empty")
    assert_true(daily.get("date"), "daily latest should include report date")
    assert_true(daily_index.get("items"), "daily history index should not be empty")
    assert_true(daily_index["items"][0]["date"] == daily["date"], "daily history latest date mismatch")
    for item in daily_index["items"]:
        archive_path = DATA / "daily" / f"{item['date']}.json"
        assert_true(archive_path.exists(), f"missing daily archive file for {item['date']}")
    assert_true(latest["metrics"]["effective_intelligence"] == len(clusters), "effective intelligence metric mismatch")
    expected_source_status = "sample" if is_sample else "normal"
    assert_true(source["status"] == expected_source_status, f"source status should be {expected_source_status}")
    assert_true(source["raw_posts_collected"] >= source["effective_posts"], "raw posts should be >= effective posts")
    if is_real_provider:
        collection_state = str((daily.get("collection_status") or {}).get("status") or "missing")
        assert_true(collection_state == "complete", f"brand collection should be complete, got {collection_state}")
    verify_conversation_contexts(latest, "latest")
    verify_conversation_contexts(daily, "daily/latest")
    verify_conversation_contexts(competitor, "competitor")
    verify_no_contextual_duplicate_items(latest.get("featured_items") or [], "latest featured_items")
    verify_no_contextual_duplicate_items(daily.get("featured_items") or [], "daily latest featured_items")
    for item in daily_index["items"]:
        archive_path = DATA / "daily" / f"{item['date']}.json"
        if archive_path.exists():
            verify_conversation_contexts(load(archive_path), f"daily/{item['date']}")
    verify_platform_trends()
    verify_diting_digests()

    tracked = [cluster for cluster in clusters if cluster.get("tracking_eligible")]
    assert_true(len(fermentation["items"]) == len(tracked), "fermentation tracked count mismatch")
    if is_sample:
        assert_true(any(cluster["score"]["sentiment"] == "positive" for cluster in clusters), "expected at least one positive opportunity cluster")
        assert_true(any(cluster["score"]["level"] in {"urgent", "high"} for cluster in clusters), "expected high risk clusters")

    for cluster in clusters:
        cluster_id = cluster["cluster_id"]
        if daily.get("summary_only") or str(cluster_id).startswith("archive-"):
            continue
        detail_path = DATA / "clusters" / f"{cluster_id}.json"
        if not detail_path.exists():
            continue
        detail = load(detail_path)
        assert_true(detail["score"]["ips"] == cluster["score"]["ips"], f"detail score mismatch for {cluster_id}")
        assert_true("evidence_chain" in detail, f"missing evidence chain for {cluster_id}")
        for key, count in detail["evidence_counts"].items():
            assert_true(len(detail["evidence_chain"].get(key, [])) == count, f"evidence count mismatch for {cluster_id}:{key}")
        assert_true("total_quotes" in detail["metrics"], f"missing quote metric for {cluster_id}")
        assert_true("total_bookmarks" in detail["metrics"], f"missing bookmark metric for {cluster_id}")

    competitor_total = sum(competitor["sentiment"].values())
    assert_true(competitor_total == competitor["volume"], "competitor sentiment total mismatch")
    if is_sample:
        assert_true(competitor["top_posts"], "sample competitor top posts should not be empty")
    if is_real_provider and source["raw_posts_collected"] == 0:
        assert_true(competitor["volume"] == 0, "empty real source should not create competitor volume")

    print("Dashboard data verification passed.")
    print(f"Data mode: {source.get('status', 'unknown')}")
    print(f"Primary signals: {len(clusters)}")
    print(f"Tracked: {len(tracked)}")
    print(f"Competitor posts: {competitor['volume']}")


def verify_lightweight_data_bundle(bundle_path: Path) -> None:
    size = bundle_path.stat().st_size
    assert_true(size <= BUNDLE_MAX_BYTES, f"dashboard-data-bundle.js should stay lightweight, got {size} bytes")
    text = bundle_path.read_text(encoding="utf-8").strip()
    prefix = "window.__DASHBOARD_DATA__ = "
    if text.startswith(prefix):
        text = text[len(prefix) :]
    if text.endswith(";"):
        text = text[:-1]
    try:
        bundle = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"dashboard-data-bundle.js should contain valid JSON payload: {exc}") from exc
    forbidden_patterns = [
        re.compile(r"^dashboard-data/daily/\d{4}-\d{2}-\d{2}\.json$"),
        re.compile(r"^dashboard-data/platform-trends/[^/]+/daily/"),
        re.compile(r"^dashboard-data/dt-digests/daily/"),
        re.compile(r"^dashboard-data/dt-digests/search/"),
    ]
    for key in bundle:
        assert_true(
            not any(pattern.search(key) for pattern in forbidden_patterns),
            f"dashboard-data-bundle.js should not inline archive detail payload: {key}",
        )


def load_public_lazy_payload(relative_path: str, label: str) -> dict:
    normalized = relative_path.replace("\\", "/").lstrip("./")
    assert_true(normalized.startswith("dashboard-data/lazy/"), f"{label} uses an invalid lazy-data path")
    assert_true(".." not in normalized.split("/"), f"{label} path traversal is not allowed")
    path = ROOT / "public" / normalized
    assert_true(path.exists(), f"{label} file is missing: {normalized}")
    payload = load(path)
    assert_true(isinstance(payload, dict), f"{label} payload should be an object")
    return payload


if __name__ == "__main__":
    main()
