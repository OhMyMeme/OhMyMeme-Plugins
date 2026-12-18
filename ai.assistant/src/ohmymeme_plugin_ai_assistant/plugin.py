from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from ohmymeme_plugin_sdk import (
    LIBRARY_EXPORT_PREVIEW,
    LIBRARY_PATCH_METADATA,
    LIBRARY_QUERY,
    TaskCancelled,
)

from . import cache, client
from .analyzer import build_messages, parse_analysis
from .settings import check_inference, validate_base_url, validate_proxy_url


# 设置写入只经过宿主的密钥操作接口。
def save_settings(ctx, args):
    patch = dict(args)
    try:
        if "base_url" in patch:
            patch["base_url"] = validate_base_url(patch["base_url"])
            if patch["base_url"] != ctx.settings.get("base_url"):
                patch.setdefault("privacy_acknowledged", False)
        for key in ("api_key", "proxy_url"):
            if key not in patch:
                continue
            change = patch[key]
            if change["operation"] == "set":
                if (
                    not change.get("value")
                    or "\n" in change["value"]
                    or "\r" in change["value"]
                ):
                    raise ValueError("invalid_" + key)
                if key == "proxy_url":
                    change["value"] = validate_proxy_url(change["value"])
            elif "value" in change:
                raise ValueError("invalid_" + key)
    except ValueError as exc:
        code = str(exc)
        message = {
            "invalid_base_url": "请填写不含凭据、查询参数或片段的 HTTP(S) 地址。",
            "invalid_api_key": "请填写 API Key，或选择保留、清除。",
            "invalid_proxy_url": "仅支持 http:// 代理，请使用可信代理或清除代理。",
        }[code]
        return dict(ok=False, error_code=code, error=message, settings=None)
    values = ctx.call("config@1", "patch", {"patch": patch})
    for key in ("api_key", "proxy_url"):
        value = values.get(key)
        values[key] = {
            "configured": bool(
                value.get("configured") if isinstance(value, dict) else value
            )
        }
    return dict(ok=True, error_code="", error="", settings=values)


# 只返回模型名或固定错误码。
def list_models(ctx, args):
    try:
        return dict(models=client.list_models(ctx.settings), error_code="", error="")
    except ValueError as exc:
        return dict(
            models=[], error_code=str(exc), error="拉取失败，请检查连接和凭据。"
        )


# 分组及其后代由宿主统一排除，ID 查询与游标分页互斥。
def _rows(ctx, ids=None, scope="all"):
    query = {"exclude_collection_ids": ctx.settings.get("excluded_collection_ids", [])}
    if ids is not None:
        for chunk in batched(dict.fromkeys(ids), 200):
            yield from ctx.call("library@1", "query", dict(query, ids=list(chunk)))[
                "items"
            ]
        return
    if scope != "all":
        query[scope] = True
    after = 0
    while True:
        page = ctx.call("library@1", "query", dict(query, limit=200, after_id=after))
        yield from page["items"]
        if not page["has_more"]:
            return
        after = page["next_after_id"]


# 统计只计入当前可见且配置匹配的缓存。
def stats(ctx, args):
    result = dict(total=0, missing_description=0, untagged=0, cached=0, error_code="")
    if not ctx.supports(LIBRARY_QUERY):
        return dict(result, error_code="host_upgrade_required")
    sig = cache.cache_signature(ctx.settings)
    buckets = {}
    for row in _rows(ctx):
        result["total"] += 1
        result["missing_description"] += not (row.get("description") or "").strip()
        result["untagged"] += not row.get("tags")
        result["cached"] += cache.has_cached(ctx, row["file_hash"], sig, buckets)
    return result


# 文件读取后立即回收，工作线程不持有路径或宿主事务。
def _preview(ctx, row):
    info = ctx.call(
        "library@1",
        "export_preview",
        dict(
            meme_id=row["id"],
            max_edge=ctx.settings.get("image_max_edge", 768),
            animated_grid=ctx.settings.get("animated_grid", True),
        ),
    )
    path = (ctx.workspace / info["path"]).resolve(strict=True)
    if not path.is_relative_to(ctx.workspace):
        raise ValueError("invalid_preview")
    try:
        data = path.read_bytes()
    finally:
        path.unlink()
    messages = build_messages(
        ctx.settings, is_animated=info["frame_count"] > 1, grid=info["grid"]
    )
    return data, info["mime_type"], messages


# 单张推理，无有效内容时禁止清空既有描述。
def _infer(ctx, row, preview):
    ctx.check_cancelled()
    settings = ctx.settings
    text = client.analyze_image(settings, *preview, cancelled=ctx.cancelled)
    parsed = parse_analysis(
        text,
        max_tags=settings.get("max_tags", 6),
        include_ocr=settings.get("include_ocr", True),
    )
    if not parsed["description"] and not parsed["tags"]:
        raise client.ClientError("empty_analysis")
    return dict(
        meme_id=row["id"],
        expected_file_hash=row["file_hash"],
        description=parsed["description"] or None,
        description_mode=settings.get("write_mode", "if_empty"),
        add_tags=parsed["tags"],
    )


# 失败项保留重试所需的身份，不含服务端响应。
def _failed(summary, row, code):
    summary["failed"] += 1
    summary["failed_items"].append(
        dict(
            meme_id=row["id"], name=row.get("name") or row["filename"], error_code=code
        )
    )


# 先回收所有预览，再并发推理，最终一次性提交短事务。
def _batch(ctx, pool, rows, summary):
    previews = []
    for row in rows:
        ctx.check_cancelled()
        try:
            previews.append((row, _preview(ctx, row)))
        except TaskCancelled:
            raise
        except Exception:
            _failed(summary, row, "preview_failed")
    futures = [
        (row, pool.submit(_infer, ctx, row, preview)) for row, preview in previews
    ]
    patches = []
    for row, future in futures:
        ctx.check_cancelled()
        try:
            patches.append(future.result())
        except TaskCancelled:
            raise
        except client.ClientError as exc:
            _failed(summary, row, exc.code)
        except Exception:
            _failed(summary, row, "analysis_failed")
    if not patches:
        return []
    ctx.check_cancelled()
    try:
        reply = ctx.call("library@1", "patch_metadata", {"items": patches})
        outcomes = {r["meme_id"]: r for r in reply["results"]}
    except TaskCancelled:
        raise
    except Exception:
        outcomes = {}
    by_id = {row["id"]: row for row in rows}
    entries = []
    for patch in patches:
        row = by_id[patch["meme_id"]]
        outcome = outcomes.get(row["id"], {})
        status = outcome.get("status", "patch_failed")
        if status in ("updated", "unchanged"):
            summary["updated" if status == "updated" else "skipped"] += 1
            entries.append(row["file_hash"])
        else:
            _failed(summary, row, outcome.get("reason") or status)
    return entries


# 显式选择、批量和自动导入共享能力与隐私检查。
def analyze(ctx, args, kind):
    summary = dict(
        processed=0, updated=0, skipped=0, failed=0, failed_items=[], error_code=""
    )
    settings = ctx.settings
    ids = None
    if kind == "import":
        if settings.get("auto_on_import") is not True:
            return summary
        payload = args.get("event", {}).get("payload")
        raw = payload.get("imported_ids") if isinstance(payload, dict) else None
        ids = (
            [x for x in raw if type(x) is int and x > 0]
            if isinstance(raw, list)
            else []
        )
        if not ids:
            return summary
    elif kind == "selection":
        ids = args["meme_ids"]
    else:
        ids = args.get("retry_ids")
    if not all(
        ctx.supports(key)
        for key in (LIBRARY_QUERY, LIBRARY_EXPORT_PREVIEW, LIBRARY_PATCH_METADATA)
    ):
        return dict(summary, error_code="host_upgrade_required")
    try:
        check_inference(settings)
    except ValueError as exc:
        return dict(summary, error_code=str(exc))
    sig = cache.cache_signature(settings)
    force = args.get("force", kind == "selection")
    limit = (
        len(ids)
        if ids is not None
        else args.get("limit", settings.get("batch_limit", 100))
    )
    selected = []
    buckets = {}
    retry = kind == "batch" and ids is not None
    if retry:
        summary["processed_ids"] = []
    for row in _rows(ctx, ids, args.get("scope", "missing_description")):
        ctx.check_cancelled()
        if not force and cache.has_cached(ctx, row["file_hash"], sig, buckets):
            summary["skipped"] += 1
            if retry:
                summary["processed_ids"].append(row["id"])
            continue
        selected.append(row)
        if len(selected) >= limit:
            break
    summary["processed"] = summary["skipped"]
    total = len(selected) + summary["processed"]
    with ThreadPoolExecutor(max_workers=settings.get("concurrency", 2)) as pool:
        for rows in batched(selected, 10):
            entries = _batch(ctx, pool, rows, summary)
            summary["processed"] += len(rows)
            progress = {
                k: summary[k] for k in ("processed", "updated", "skipped", "failed")
            }
            # 取消时宿主可能清空 result，进度保留已完成批次的重试信息。
            if retry:
                summary["processed_ids"].extend(row["id"] for row in rows)
                progress["processed_ids"] = summary["processed_ids"]
                progress["failed_items"] = summary["failed_items"]
            progress.update(
                total=total, current_name=rows[-1].get("name") or rows[-1]["filename"]
            )
            # 即使写缓存时取消，已提交的图片也不应重新排队。
            try:
                if not cache.record_batch(ctx, entries, sig):
                    summary["error_code"] = "cache_write_failed"
            finally:
                ctx.report(progress)
    if kind != "import" and summary["updated"] and ctx.supports("notify@1"):
        try:
            ctx.call(
                "notify@1",
                "show",
                dict(
                    title="AI 识图助手", message=f"已更新 {summary['updated']} 张图片。"
                ),
            )
        except TaskCancelled:
            raise
        except Exception:
            pass
    return summary


class Assistant:
    # 事件投递只确认接收，分析由宿主的触发任务执行。
    def register(self, registrar):
        registrar.event("import.completed", lambda event: None)
        registrar.action("save-settings", save_settings)
        registrar.action(
            "test-connection", lambda ctx, args: client.test_connection(ctx.settings)
        )
        registrar.action("list-models", list_models)
        registrar.action("stats", stats)
        registrar.action(
            "clear-cache", lambda ctx, args: dict(cleared=cache.clear_all(ctx))
        )
        registrar.action(
            "analyze-selection", lambda ctx, args: analyze(ctx, args, "selection")
        )
        registrar.action("analyze-batch", lambda ctx, args: analyze(ctx, args, "batch"))
        registrar.action(
            "analyze-imported", lambda ctx, args: analyze(ctx, args, "import")
        )
