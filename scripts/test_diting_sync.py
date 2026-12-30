#!/usr/bin/env python3
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import sync_dt_digests as sync_module
from scripts.sync_dt_digests import (
    build_digest_index,
    build_diting_search_indexes,
    clean_tg_markdown_links,
    details_to_sync,
    merge_targeted_digest_entries,
    merge_structured_tg_media,
    parse_date_filters,
    multiline_text,
    strip_repeated_tg_title,
    strip_tg_channel_recommendations,
    structured_tg_item,
    tg_item_filter_reason,
)
from src.pipeline.content_policy import tg_reply_policy_reason


def main() -> None:
    assert parse_date_filters(["2026-08-30,2026-08-29", "2026-08-30"]) == ["2026-08-30", "2026-08-29"]

    digest_index = build_digest_index(
        [
            {"kind": "tg", "date": "2026-08-31", "item_count": 2, "detail_available": True},
            {"kind": "ai", "date": "2026-08-30", "item_count": 1, "detail_available": True},
        ],
        "2026-08-31T00:30:00Z",
        "https://example.test/dt",
        60,
    )
    assert digest_index["counts"] == {"ai": 1, "tg": 1}
    assert digest_index["latest"] == {"ai": "2026-08-30", "tg": "2026-08-31"}
    assert digest_index["latest_date"] == "2026-08-31"
    assert len(digest_index["items"]) == 2

    digest_entries = [
        {"kind": "tg", "date": "2026-08-31", "item_count": 38},
        {"kind": "ai", "date": "2026-08-31", "item_count": 7},
        {"kind": "tg", "date": "2026-08-30", "item_count": 55},
        {"kind": "tg", "date": "2026-08-29", "item_count": 68},
    ]
    selected = details_to_sync(digest_entries, 60, ["tg"], ["2026-08-30", "2026-08-29"])
    assert [entry["date"] for entry in selected] == ["2026-08-30", "2026-08-29"]

    merged_entries = merge_targeted_digest_entries(
        {
            "items": [
                {"kind": "ai", "date": "2026-08-30", "item_count": 6},
                {"kind": "tg", "date": "2026-08-28", "item_count": 32, "filtered_count": 1},
            ]
        },
        selected,
    )
    assert [entry["date"] for entry in merged_entries if entry["kind"] == "tg"] == [
        "2026-08-30",
        "2026-08-29",
        "2026-08-28",
    ]
    assert not any(entry["date"] == "2026-08-31" for entry in merged_entries)
    assert next(entry for entry in merged_entries if entry["date"] == "2026-08-28")["filtered_count"] == 1

    merged_without_empty = merge_targeted_digest_entries(
        {"items": [{"kind": "ai", "date": "2026-08-31", "item_count": 0}]},
        [],
        {("ai", "2026-08-31")},
    )
    assert not merged_without_empty

    raw_summary = "第一段  \n\n第二段\n  第三段"
    assert multiline_text(raw_summary) == "第一段\n\n第二段\n第三段"
    assert strip_repeated_tg_title("第一段", "第一段\n\n第二段") == "第二段"
    assert strip_repeated_tg_title("标题", "第一段\n\n第二段") == "第一段\n\n第二段"
    zaihua_tail = (
        "正文\n\n"
        "[Theregister](https://www.theregister.com/off-prem/2026/08/25/example)\n\n"
        "🌸 [在花频道](http://t.me/ZaiHuaPd) · [茶馆水群](https://t.me/zaihuachat) · [投稿通道](http://t.me/ZaiHuabot)"
    )
    stripped_tail = strip_tg_channel_recommendations(zaihua_tail)
    assert "在花频道" not in stripped_tail
    assert "茶馆水群" not in stripped_tail
    assert "投稿通道" not in stripped_tail
    assert clean_tg_markdown_links(stripped_tail).endswith("Theregister")
    assert strip_tg_channel_recommendations("正文\n@aigc1024") == "正文"
    assert strip_tg_channel_recommendations("正文\n\n互联网从业者专属\n@https1024") == "正文"
    assert strip_tg_channel_recommendations("正文\n\n@inside1024\n#行业内幕 #职场潜规则") == "正文\n\n#行业内幕 #职场潜规则"

    structured = {
        "kind": "tg",
        "sections": [
            {
                "items": [
                    {
                        "id": "aigc1024-100",
                        "message_id": "100",
                        "channel": "aigc1024",
                        "url": "https://t.me/aigc1024/100",
                        "title": "第一段",
                        "summary": raw_summary,
                    }
                ]
            }
        ],
    }
    html_sections = [
        {
            "title": "TG 频道精选",
            "items": [
                {
                    "id": "aigc1024-100",
                    "title": "第一段",
                    "summary": "第一段 第二段 第三段",
                    "url": "https://t.me/aigc1024/100",
                }
            ],
        }
    ]
    merged = merge_structured_tg_media(html_sections, structured, "https://codew1028.github.io/dt")
    assert merged[0]["items"][0]["summary"] == "第二段\n第三段"

    normalized = structured_tg_item(structured["sections"][0]["items"][0], "https://codew1028.github.io/dt")
    assert normalized["summary"] == "第二段\n第三段"

    structured_tg_link = structured_tg_item({
        "id": "zaihuapd-43388",
        "message_id": "43388",
        "channel": "zaihuapd",
        "url": "https://t.me/zaihuapd/43388",
        "title": "SpaceX 计划明年将英伟达 Vera Rubin NVL72 送入太空",
        "summary": zaihua_tail,
    }, "https://codew1028.github.io/dt")
    assert "https://www.theregister.com" not in structured_tg_link["summary"]
    assert "Theregister" in structured_tg_link["summary"]
    assert "在花频道" not in structured_tg_link["summary"]

    structured_tg_bare_handle = structured_tg_item({
        "id": "aigc1024-23609",
        "message_id": "23609",
        "channel": "aigc1024",
        "url": "https://t.me/aigc1024/23609",
        "title": "豆包工作",
        "summary": "豆包工作\n\n这里领会员 doubao.com/work\n@aigc1024",
    }, "https://codew1028.github.io/dt")
    assert "@aigc1024" not in structured_tg_bare_handle["summary"]
    assert "这里领会员" in structured_tg_bare_handle["summary"]

    structured_tg_promo_handle = structured_tg_item({
        "id": "inside1024-83758",
        "message_id": "83758",
        "channel": "inside1024",
        "url": "https://t.me/inside1024/83758",
        "title": "年轻人变专家",
        "summary": "年轻人变专家\n\n互联网从业者专属\n@https1024",
    }, "https://codew1028.github.io/dt")
    assert not structured_tg_promo_handle.get("summary")

    zero_byte_reply = structured_tg_item({
        "id": "zaihuapd-43376",
        "message_id": "43376",
        "channel": "zaihuapd",
        "url": "https://t.me/zaihuapd/43376",
        "title": "评论媒体测试",
        "summary": "评论媒体测试\n\n正文",
        "reply_count": 1,
        "replies_fetched": 1,
        "replies": [
            {
                "id": "411144",
                "time": "09:50",
                "sender_name": "匿名",
                "media": [
                    {
                        "type": "video",
                        "publish_status": "published",
                        "url": "assets/tg-media/2026-08-26/comments/c-411144-1.mp4",
                        "size_bytes": 0,
                    }
                ],
            }
        ],
    }, "https://codew1028.github.io/dt")
    assert zero_byte_reply.get("replies_visible") == 0
    assert not zero_byte_reply.get("replies")

    assert tg_item_filter_reason({
        "title": "最新AI爆剧",
        "summary": "谁还没冲！景甜被操到失禁喷水装死，骚穴却夹得更紧流水不停……",
    }) == "low_value_adult"
    assert tg_item_filter_reason({"title": "Claude 挂了？", "summary": "Claude 挂了？"}) == "short_status_chatter"
    assert tg_item_filter_reason({"title": "Claude 挂了？", "summary": "Claude 恢复计划和替代方案整理如下"}) is None
    assert tg_reply_policy_reason("要几把完蛋了") == "blocked"
    assert tg_reply_policy_reason("印度人加 AI 配合起来，简直是灾难") == "blocked"
    assert tg_reply_policy_reason("这是正常的技术讨论") is None

    with tempfile.TemporaryDirectory() as temporary:
        target = Path(temporary) / "dt-digests"
        ai_dir = target / "daily" / "ai"
        ai_dir.mkdir(parents=True)
        daily_payloads = {
            "2026-12-29": {
                "date": "2026-12-29",
                "sections": [
                    {
                        "title": "模型发布",
                        "items": [
                            {"title": "新模型发布", "summary": "第一条内容", "source": "来源A", "links": []},
                            {"title": "第二条", "summary": "第二条内容", "source": "来源B", "links": [{"label": "链接", "href": "https://example.test/a"}]},
                        ],
                    }
                ],
            },
            "2026-12-28": {
                "date": "2026-12-28",
                "sections": [{"title": "观点", "items": [{"title": "第三条", "summary": "第三条内容"}]}],
            },
            "2026-12-20": {
                "date": "2026-12-20",
                "sections": [{"title": "观点", "items": [{"title": "旧内容", "summary": "旧内容摘要"}]}],
            },
        }
        for date_text, payload in daily_payloads.items():
            (ai_dir / f"{date_text}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        entries = [
            {"kind": "ai", "date": date_text, "detail_available": True}
            for date_text in sorted(daily_payloads, reverse=True)
        ]
        stale_dir = target / "search" / "ai"
        stale_dir.mkdir(parents=True)
        (stale_dir / "stale.json").write_text("{}", encoding="utf-8")

        original_max = sync_module.SEARCH_SHARD_MAX_ITEMS
        sync_module.SEARCH_SHARD_MAX_ITEMS = 2
        try:
            build_diting_search_indexes(target, entries, "2026-12-29T00:00:00Z")
        finally:
            sync_module.SEARCH_SHARD_MAX_ITEMS = original_max

        manifest = json.loads((stale_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema_version"] == 1
        assert manifest["total_items"] == 4
        assert manifest["total_dates"] == 3
        assert set(manifest["facets"]["sections"]) == {"观点", "模型发布"}
        assert manifest["facets"]["channels"] == []
        assert len(manifest["shards"]) == 3
        assert manifest["shards"][0]["start_date"] == "2026-12-29"
        assert manifest["shards"][0]["end_date"] == "2026-12-29"
        assert manifest["shards"][0]["item_count"] == 2
        assert manifest["shards"][1]["end_date"] == "2026-12-28"
        assert manifest["shards"][-1]["end_date"] == "2026-12-20"
        first_shard = json.loads((target / "search" / "ai" / "2026-12-28-01.json").read_text(encoding="utf-8"))
        assert first_shard["items"][0]["ref"] == "ai:2026-12-29:0"
        assert first_shard["items"][0]["source"] == "来源A"
        assert first_shard["items"][1]["ref"] == "ai:2026-12-29:1"
        assert first_shard["items"][1]["links"] == ["链接 https://example.test/a"]
        assert not (stale_dir / "stale.json").exists()
    print("Diting sync tests passed.")


if __name__ == "__main__":
    main()
