"""WxPusher 推送封装。

API 文档: https://wxpusher.zjiecode.com/docs/

策略:
- 把多条 Item 按 category 分组聚合成一条 HTML 「晨报」消息推送
- 根据完整 HTML 的字符数和 UTF-8 字节数分批
- 失败重试 2 次
"""
from __future__ import annotations

import html
import logging
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx

from .config import AppConfig
from .models import Item

log = logging.getLogger(__name__)

API_URL = "https://wxpusher.zjiecode.com/api/send/message"
# 官方限制为 40,000 字符及 65,535 UTF-8 字节；为服务端 HTML 转换预留空间。
TITLE_MAX = 80
BODY_MAX_CHARS = 38_000
BODY_MAX_BYTES = 60_000

# 分类元数据：显示名、emoji、推送排序权重
CATEGORY_META: "OrderedDict[str, dict]" = OrderedDict(
    [
        ("rate", {"label": "今日汇率", "icon": "💱", "color": "#f0ad4e"}),
        ("tech", {"label": "科技要闻", "icon": "💻", "color": "#4a90e2"}),
        ("politics", {"label": "时事政治", "icon": "🌐", "color": "#9b59b6"}),
        ("other", {"label": "其他", "icon": "📰", "color": "#888"}),
    ]
)


def _truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _bj_today() -> str:
    """北京时间今天的日期字符串，用于晨报标题。"""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %A")


def _group_by_category(items: list[Item]) -> "OrderedDict[str, list[Item]]":
    bucket: "OrderedDict[str, list[Item]]" = OrderedDict()
    for cat in CATEGORY_META:
        bucket[cat] = []
    for it in items:
        cat = it.category if it.category in CATEGORY_META else "other"
        bucket[cat].append(it)
    return OrderedDict((k, v) for k, v in bucket.items() if v)


def _render_item(it: Item, max_summary: int, color: str) -> str:
    title = html.escape(it.title)
    source = html.escape(it.source)
    url = html.escape(it.url, quote=True)
    raw_summary = (it.summary or "").strip()
    if raw_summary.startswith("<"):
        summary_html = raw_summary
    else:
        summary_html = html.escape(_truncate(raw_summary, max_summary))
    summary_block = (
        f'<div style="color:#555;font-size:13px;line-height:1.5;margin-top:4px;">'
        f"{summary_html}</div>"
        if summary_html
        else ""
    )
    return (
        f'<div style="margin:0 0 12px 0;padding:8px 10px;'
        f'border-left:3px solid {color};background:#f7f9fc;border-radius:3px;">'
        f'<div style="font-size:12px;color:#888;">{source}</div>'
        f'<div style="font-weight:bold;margin:4px 0;font-size:14px;">'
        f'<a href="{url}" style="color:#1f6feb;text-decoration:none;">{title}</a></div>'
        f"{summary_block}"
        f"</div>"
    )


def _render_html(grouped: "OrderedDict[str, list[Item]]", max_summary: int) -> str:
    parts: list[str] = []
    parts.append(
        f'<div style="font-size:20px;font-weight:bold;margin-bottom:8px;">'
        f"📨 InfoBot 晨报</div>"
        f'<div style="color:#888;font-size:12px;margin-bottom:14px;">{_bj_today()}</div>'
    )
    total = sum(len(v) for v in grouped.values())
    parts.append(
        f'<div style="color:#888;font-size:12px;margin-bottom:14px;">'
        f"今日共 {total} 条新内容</div>"
    )

    for cat, items in grouped.items():
        meta = CATEGORY_META[cat]
        parts.append(
            f'<div style="font-size:16px;font-weight:bold;margin:16px 0 8px 0;'
            f'padding-bottom:4px;border-bottom:2px solid {meta["color"]};">'
            f'{meta["icon"]} {meta["label"]} '
            f'<span style="color:#888;font-weight:normal;font-size:12px;">'
            f"({len(items)})</span></div>"
        )
        for it in items:
            parts.append(_render_item(it, max_summary, meta["color"]))
    return "".join(parts)


def _fits(body: str) -> bool:
    return len(body) <= BODY_MAX_CHARS and len(body.encode("utf-8")) <= BODY_MAX_BYTES


def _batches(items: list[Item], max_summary: int) -> list[tuple[list[Item], str]]:
    batches: list[tuple[list[Item], str]] = []
    pending: list[Item] = []
    body = ""
    for item in items:
        candidate = [*pending, item]
        rendered = _render_html(_group_by_category(candidate), max_summary)
        if _fits(rendered):
            pending, body = candidate, rendered
            continue

        if pending:
            batches.append((pending, body))
            pending, body = [], ""
            rendered = _render_html(_group_by_category([item]), max_summary)

        if not _fits(rendered):
            # 不截断 HTML：保留标题和原链接，只省略这张卡片的摘要。
            compact = replace(
                item,
                title=_truncate(item.title, 300),
                source=_truncate(item.source, 120),
                summary="",
            )
            rendered = _render_html(_group_by_category([compact]), max_summary)
            if not _fits(rendered):
                log.error("card exceeds WxPusher limit even without summary: %s", item.fingerprint)
                continue
            log.warning("omitted oversized push summary: %s", item.fingerprint)
        pending, body = [item], rendered
    if pending:
        batches.append((pending, body))
    return batches


def push(config: AppConfig, items: list[Item]) -> list[Item]:
    """返回 WxPusher 受理的条目（不代表客户端送达）；预览不返回已受理条目。"""
    if not items:
        return []

    if config.dry_run:
        log.warning("DRY_RUN=true，跳过真实推送，将打印内容到日志")
        for cat, batch in _group_by_category(items).items():
            meta = CATEGORY_META[cat]
            log.info("--- %s %s (%d) ---", meta["icon"], meta["label"], len(batch))
            for it in batch:
                log.info("[DRY] %s | %s", it.source, it.title)
        return []

    if not config.wxpusher_token or not config.wxpusher_uids:
        log.error("WXPUSHER_APP_TOKEN 或 WXPUSHER_UIDS 未配置，无法推送")
        return []

    accepted: list[Item] = []
    batches = _batches(items, config.settings.max_content_length)
    total_batch = len(batches)
    for idx, (batch, body) in enumerate(batches, 1):
        suffix = f"（{idx}/{total_batch}）" if total_batch > 1 else ""
        title = _truncate(
            f"{config.settings.title_prefix} 晨报 {_bj_today()} · "
            f"{len(batch)} 条{suffix}",
            TITLE_MAX,
        )
        payload = {
            "appToken": config.wxpusher_token,
            "content": body,
            "summary": title,
            "contentType": 2,  # 2 = HTML
            "uids": config.wxpusher_uids,
        }
        log.info("push batch %d/%d: %d items, %d UTF-8 bytes",
                 idx, total_batch, len(batch), len(body.encode("utf-8")))
        if _post_with_retry(payload):
            accepted.extend(batch)
        if idx < total_batch:
            time.sleep(0.5)
    return accepted


def _post_with_retry(payload: dict, attempts: int = 3) -> bool:
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            resp = httpx.post(API_URL, json=payload, timeout=20.0)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 1000:
                log.warning("push rejected (%s): %s", data.get("code"), data.get("msg"))
                return False
            results = data.get("data")
            expected = set(payload["uids"])
            accepted = set()
            rejected = set()
            if isinstance(results, list):
                for result in results:
                    if not isinstance(result, dict) or not isinstance(result.get("uid"), str):
                        continue
                    uid = result["uid"]
                    if uid in expected:
                        (accepted if result.get("code") == 1000 else rejected).add(uid)
            if accepted != expected or rejected:
                log.warning("push incomplete: %d/%d target(s) accepted",
                            len(accepted - rejected), len(expected))
                return False
            log.info("push ok: %d target(s) accepted", len(expected))
            return True
        except Exception as e:
            last_err = e
            log.warning("push attempt %d failed: %s", i + 1, e)
            time.sleep(2 ** i)
    log.error("push failed after retries: %s", last_err)
    return False
