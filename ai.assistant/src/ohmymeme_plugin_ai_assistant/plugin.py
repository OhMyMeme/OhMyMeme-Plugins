from concurrent.futures import ThreadPoolExecutor
from itertools import batched

from ohmymeme_plugin_sdk import (
    LIBRARY_EXPORT_PREVIEW,
    LIBRARY_PATCH_METADATA,
    LIBRARY_QUERY,
    TaskCancelled,
    logged_action,
)

from . import cache, client
from .analyzer import (
    build_messages,
    build_query_messages,
    exact_emoji_tag,
    parse_analysis,
    search_concepts,
    search_score,
)
from .settings import check_inference, validate_base_url, validate_proxy_url


# 设置写入只经过宿主的密钥操作接口。
def save_settings(ctx, args):
    patch = dict(args)
    try:
        if "base_url" in patch:
            patch["base_url"] = validate_base_url(patch["base_url"])
            if patch["base_url"] != ctx.settings.get("base_url"):
                patch.setdefault("privacy_acknowledged", False)
                patch.setdefault("text_privacy_acknowledged", False)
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
                    if change["value"] != ctx.settings.get("proxy_url", ""):
                        patch.setdefault("text_privacy_acknowledged", False)
            elif "value" in change:
                raise ValueError("invalid_" + key)
            elif (
                key == "proxy_url"
                and change["operation"] == "clear"
                and ctx.settings.get(key)
            ):
                patch.setdefault("text_privacy_acknowledged", False)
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
            ctx.check_cancelled()
            yield from ctx.call("library@1", "query", dict(query, ids=list(chunk)))[
                "items"
            ]
        return
    if scope != "all":
        query[scope] = True
    after = 0
    while True:
        ctx.check_cancelled()
        page = ctx.call("library@1", "query", dict(query, limit=200, after_id=after))
        yield from page["items"]
        if not page["has_more"]:
            return
        next_after = page["next_after_id"]
        if type(next_after) is not int or next_after <= after:
            raise ValueError("invalid_query_cursor")
        after = next_after


# 统计只计入当前可见且配置匹配的缓存。
def stats(ctx, args):
    result = dict(total=0, missing_description=0, untagged=0, cached=0, error_code="")
    if not ctx.supports(LIBRARY_QUERY):
        ctx.log("warning", "统计图库失败：宿主能力不足")
        return dict(result, error_code="host_upgrade_required")
    sig = cache.cache_signature(ctx.settings)
    buckets = {}
    for row in _rows(ctx):
        result["total"] += 1
        result["missing_description"] += not (row.get("description") or "").strip()
        result["untagged"] += not row.get("tags")
        result["cached"] += cache.has_cached(ctx, row["file_hash"], sig, buckets)
    ctx.log(
        "info",
        "统计完成：总数 %d，缺少描述 %d，未标记 %d，缓存命中 %d"
        % (
            result["total"],
            result["missing_description"],
            result["untagged"],
            result["cached"],
        ),
    )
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


# 仅取指定且未排除的图片，预览导出后再次核对其身份和分组资格。
def _search_image(ctx, image_id):
    row = next(_rows(ctx, [image_id]), None)
    if row is None or row["id"] != image_id:
        raise client.ClientError("image_unavailable")
    try:
        preview = _preview(ctx, row)
    except TaskCancelled:
        raise
    except Exception:
        raise client.ClientError("preview_failed") from None
    current = next(_rows(ctx, [image_id]), None)
    if (
        current is None
        or current["id"] != image_id
        or current["file_hash"] != row["file_hash"]
    ):
        raise client.ClientError("image_unavailable")
    ctx.check_cancelled()
    return client.analyze_image(ctx.settings, *preview, cancelled=ctx.cancelled)


# 搜索只发送查询词或选中图片，图库候选的描述与标签留在本机。
def search_library(ctx, args):
    result = dict(version=1, hits=[], error_code="")
    query, image_id, limit = args["query"], args["image_id"], args["limit"]
    if not ((query.strip() and image_id == 0) or (query == "" and image_id > 0)):
        return dict(result, error_code="invalid_search_input")
    if not ctx.supports(LIBRARY_QUERY) or (
        image_id and not ctx.supports(LIBRARY_EXPORT_PREVIEW)
    ):
        ctx.log("warning", "搜索失败：宿主能力不足")
        return dict(result, error_code="host_upgrade_required")
    ctx.check_cancelled()
    try:
        check_inference(ctx.settings, text=not image_id)
    except ValueError as exc:
        return dict(result, error_code=str(exc))
    try:
        if image_id:
            raw = _search_image(ctx, image_id)
        else:
            raw = client.analyze_query(
                ctx.settings,
                build_query_messages(ctx.settings, query),
                cancelled=ctx.cancelled,
            )
        ctx.check_cancelled()
        analysis = parse_analysis(
            raw,
            max_tags=15,
            include_ocr=bool(image_id and ctx.settings.get("include_ocr", True)),
        )
        if (
            not analysis["description"]
            and not analysis["tags"]
            and not exact_emoji_tag(query)
        ):
            return dict(result, error_code="empty_analysis")
        concepts = search_concepts(analysis, query)
        if not concepts:
            return dict(result, error_code="empty_analysis")
        scores = {}
        for row in _rows(ctx):
            ctx.check_cancelled()
            candidate = row["id"]
            if type(candidate) is not int or candidate <= 0 or candidate == image_id:
                continue
            score = search_score(concepts, row)
            if score > 0:
                scores[candidate] = max(score, scores.get(candidate, 0))
        ctx.check_cancelled()
        ranked = sorted(scores, key=lambda candidate: (-scores[candidate], candidate))
        for batch in batched(ranked, limit):
            # 分页期间可能有分组变化，提交前重新核对命中的可见资格。
            eligible = {row["id"] for row in _rows(ctx, batch)}
            for candidate in batch:
                if candidate in eligible:
                    result["hits"].append(dict(id=candidate, score=scores[candidate]))
                    if len(result["hits"]) == limit:
                        break
            if len(result["hits"]) == limit:
                break
        if result["hits"]:
            # 补齐候选期间早先命中可能失去资格，最后统一复核整份排名。
            eligible = {
                row["id"] for row in _rows(ctx, [hit["id"] for hit in result["hits"]])
            }
            result["hits"] = [hit for hit in result["hits"] if hit["id"] in eligible]
        ctx.check_cancelled()
        ctx.log("info", "搜索完成：返回 %d 个候选" % len(result["hits"]))
        return result
    except TaskCancelled:
        raise
    except client.ClientError as exc:
        code = exc.code
        if code not in (
            "image_unavailable",
            "preview_failed",
            "auth_failed",
            "request_failed",
            "invalid_response",
        ) and not (
            type(exc.status) is int
            and 100 <= exc.status <= 599
            and code == f"http_{exc.status}"
        ):
            code = "inference_failed"
        ctx.log("warning", "搜索失败：%s" % code)
        return dict(result, hits=[], error_code=code)
    except Exception:
        ctx.log("error", "搜索失败：未知错误")
        return dict(result, hits=[], error_code="search_failed")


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
            ctx.log("info", "自动识别已跳过：未启用导入触发")
            return summary
        payload = args.get("event", {}).get("payload")
        raw = payload.get("imported_ids") if isinstance(payload, dict) else None
        ids = (
            [x for x in raw if type(x) is int and x > 0]
            if isinstance(raw, list)
            else []
        )
        if not ids:
            ctx.log("info", "自动识别已跳过：没有新增图片")
            return summary
    elif kind == "selection":
        ids = args["meme_ids"]
    else:
        ids = args.get("retry_ids")
    if not all(
        ctx.supports(key)
        for key in (LIBRARY_QUERY, LIBRARY_EXPORT_PREVIEW, LIBRARY_PATCH_METADATA)
    ):
        ctx.log("warning", "识别失败：宿主能力不足")
        return dict(summary, error_code="host_upgrade_required")
    try:
        check_inference(settings)
    except ValueError as exc:
        ctx.log("warning", "识别失败：%s" % exc)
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
    batch_count = (len(selected) + 9) // 10
    ctx.log(
        "info",
        "识别目标准备完成：待处理 %d，已跳过 %d，总数 %d"
        % (len(selected), summary["skipped"], total),
    )
    with ThreadPoolExecutor(max_workers=settings.get("concurrency", 2)) as pool:
        for batch_index, rows in enumerate(batched(selected, 10), 1):
            ctx.log(
                "info",
                "开始处理批次 %d/%d：%d 张" % (batch_index, batch_count, len(rows)),
            )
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
            ctx.log(
                "info",
                "批次处理完成：已处理 %d，更新 %d，跳过 %d，失败 %d"
                % (
                    summary["processed"],
                    summary["updated"],
                    summary["skipped"],
                    summary["failed"],
                ),
            )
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
        registrar.action("save-settings", logged_action("保存设置", save_settings))
        registrar.action(
            "test-connection",
            logged_action(
                "测试连接", lambda ctx, args: client.test_connection(ctx.settings)
            ),
        )
        registrar.action("list-models", logged_action("列出模型", list_models))
        registrar.action("stats", logged_action("读取统计", stats))
        registrar.action("search-library", logged_action("搜索图库", search_library))
        registrar.action(
            "clear-cache",
            logged_action(
                "清理缓存", lambda ctx, args: dict(cleared=cache.clear_all(ctx))
            ),
        )
        registrar.action(
            "analyze-selection",
            logged_action(
                "分析选中图片", lambda ctx, args: analyze(ctx, args, "selection")
            ),
        )
        registrar.action(
            "analyze-batch",
            logged_action("批量分析图片", lambda ctx, args: analyze(ctx, args, "batch")),
        )
        registrar.action(
            "analyze-imported",
            logged_action("分析新导入图片", lambda ctx, args: analyze(ctx, args, "import")),
        )
