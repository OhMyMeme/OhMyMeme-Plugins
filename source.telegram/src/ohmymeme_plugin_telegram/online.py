import hashlib
import json
import re
import unicodedata
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ohmymeme_plugin_sdk import TaskCancelled
from ohmymeme_plugin_sdk.rpc import RpcError

from . import media
from .bot import BotClient, BotError, parse_sets

_STATUSES = ("imported", "linked", "already_member", "rejected")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)", re.I)


def batch_name():
    # 任务启动时只取一次本地时间，同秒冲突由宿主原子分配。
    return datetime.now().strftime("TG-%Y-%m-%d-%H%M%S")


def _folder(title, name, used):
    # 目录名与原始显示标题分离，截断后仍为消歧后缀预留空间。
    text = unicodedata.normalize("NFC", title)
    text = re.sub(r'[\x00-\x1f\x7f\ud800-\udfff/\\:*?"<>|]', "_", text)
    text = text.strip().lstrip(". ~").rstrip(". ") or name
    if _RESERVED.match(text) or text.casefold() == "thumbnails":
        text = "_" + text
    counter = 0
    while True:
        suffix = f"-{name[:40]}" if counter else ""
        if counter > 1:
            suffix += f"-{counter}"
        base = text[: 64 - len(suffix)]
        base = base.encode()[: 255 - len(suffix)].decode(errors="ignore").rstrip(". ")
        candidate = (base or "_") + suffix
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
        counter += 1


def _client(context):
    # 只把当前配置快照的凭据交给网络客户端。
    context.check_cancelled()
    return BotClient(
        context.settings.get("bot_token", ""),
        context,
        proxy=context.settings.get("proxy_url") or None,
    )


def preview(context, text):
    """返回逐包预览及无效行号。"""
    with _client(context) as client:
        return client.preview(text)


def _digest(pack):
    # 包名及有序元数据绑定重试序号，摘要之外不输出文件 ID。
    data = json.dumps(
        [pack["name"], pack["stickers"]], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _retry_state(retry):
    # 在获取任何新标题前预留整个批次已经分配的目录。
    allocated = {}
    assigned = set()
    for entry in retry.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("allocated"), list):
            raise BotError("invalid_retry")
        for value in entry["allocated"]:
            if (
                not isinstance(value, str)
                or not value
                or _folder(value, "_", set()) != value
            ):
                raise BotError("invalid_retry")
            if allocated.setdefault(value.casefold(), value) != value:
                raise BotError("invalid_retry")
        folder = entry.get("folder")
        if folder == "" and entry.get("digest") == "" and entry.get("indices") == []:
            continue
        if (
            not isinstance(folder, str)
            or folder not in entry["allocated"]
            or folder.casefold() in assigned
            or not isinstance(entry.get("digest"), str)
            or not re.fullmatch("[0-9a-f]{64}", entry["digest"])
            or not isinstance(entry.get("indices"), list)
            or not entry["indices"]
            or any(type(i) is not int or i < 1 for i in entry["indices"])
        ):
            raise BotError("invalid_retry")
        assigned.add(folder.casefold())
    return allocated


def _indices(pack, digest, entry):
    # 重试只接受原清单中明确选中的序号，保持来源顺序。
    count = len(pack["stickers"])
    if not entry["digest"]:
        return range(1, count + 1)
    if entry.get("digest") != digest:
        raise BotError("pack_changed")
    indices = entry.get("indices")
    if any(i > count for i in indices):
        raise BotError("invalid_retry")
    return sorted(set(indices))


def _tool(context, cache):
    # 配置是任务快照，成功和不可用结果均仅在本次导入复用。
    if not cache:
        grant = context.settings.get("ffmpeg_path")
        try:
            path = context.resolve_path(grant, "execute") if grant else None
        except TaskCancelled:
            raise
        except Exception:
            path = None
        if not path:
            cache["error"] = "no_ffmpeg"
        else:
            try:
                media.check_ffmpeg(path, check_cancelled=context.check_cancelled)
            except media.MediaError as exc:
                if exc.code == "process_not_drained":
                    raise
                cache["error"] = exc.code
            else:
                cache["path"] = path
    if "error" in cache:
        raise media.MediaError(cache["error"])
    return cache["path"]


def _convert(context, path, cache):
    # 下载文件归本用例，未排空进程的独立临时目录仍由任务所有者接管。
    try:
        context.check_cancelled()
        data = path.read_bytes()
    finally:
        path.unlink(missing_ok=True)
    ffmpeg = None
    if media.detect_extension(data) == ".webm":
        ffmpeg = _tool(context, cache)
    return media.convert_media(
        data,
        workspace=context.workspace,
        ffmpeg_path=ffmpeg,
        output_format=context.settings.get("output_format", "webp"),
        quality=context.settings.get("quality", "standard"),
        check_cancelled=context.check_cancelled,
    )


def _failure(report, index, code, status="failed"):
    # 单张失败和拒绝分开计数，保留原始包内序号。
    report[status] += 1
    report["failures"].append({"index": index, "code": code})


def submit_group(context, batch, name, folder, items):
    # 回执中的身份必须延续原组。全拒绝时宿主可能尚未分配目录。
    payload = {"collection_path": [batch["name"], folder], "items": items}
    for item in items:
        item["position"] = int(item["client_id"]) - 1
    parent = batch.get("batch_token")
    child = batch["groups"].get(name)
    if parent:
        payload["batch_token"] = parent
    if child:
        payload["collection_token"] = child
    reply = context.call("library.import@1", "import_grouped_batch", payload)
    rows = reply.get("results") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or len(rows) != len(items):
        return None
    expected = {i["client_id"] for i in items}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("client_id"), str):
            return None
        if row["client_id"] not in expected or row.get("status") not in _STATUSES:
            return None
        expected.remove(row["client_id"])
        if row["status"] != "rejected" and (
            type(row.get("meme_id")) is not int or row["meme_id"] <= 0
        ):
            return None
    if all(row["status"] == "rejected" for row in rows):
        return reply
    path = reply.get("collection_path")
    tokens = reply.get("batch_token"), reply.get("collection_token")
    if (
        not isinstance(path, list) or len(path) != 2
        or not all(isinstance(v, str) and v.strip() for v in (*path, *tokens))
        or (parent and tokens[0] != parent) or (child and tokens[1] != child)
    ):
        return None
    batch["batch_token"], batch["groups"][name] = tokens
    batch["name"] = path[0]
    return reply


def _submit(context, submit, report, items):
    # 按 client_id 核对整批回执，禁止基于返回数组位置推断成功。
    context.check_cancelled()
    try:
        reply = submit(report["name"], report["folder"], items)
    except RpcError:
        context.check_cancelled()
        return "import_failed"
    results = reply.get("results") if isinstance(reply, dict) else None
    statuses = {}
    if isinstance(results, list):
        for row in results:
            if not isinstance(row, dict):
                continue
            key = row.get("client_id")
            if isinstance(key, str):
                statuses[key] = row.get("status") if key not in statuses else None
    if set(statuses) != {item["client_id"] for item in items} or any(
        status not in _STATUSES for status in statuses.values()
    ):
        return "invalid_import_result"
    for item in items:
        key = item["client_id"]
        status = statuses.get(key)
        if status == "rejected":
            _failure(report, int(key), "rejected", status)
        else:
            report[status] += 1
        (Path(context.workspace) / item["path"]).unlink(missing_ok=True)
    context.report({key: report[key] for key in ("name", *_STATUSES, "failed")})
    context.check_cancelled()


def _import_pack(context, client, pack, indices, report, include_tags, submit, cache):
    # 每包串行转换、按来源顺序提交，退出时关闭预取并清理未提交产物。
    root = Path(context.workspace)
    stickers = (pack["stickers"][i - 1] for i in indices)
    with TemporaryDirectory(dir=root) as folder, closing(
        client.download_ordered(stickers)
    ) as downloads:
        items = []
        total = len(indices)

        def progress(stage, number):
            # 等待下载和转换期间保留已经提交的统计，重试时只计算本轮选项。
            snapshot = {key: report[key] for key in ("name", *_STATUSES, "failed")}
            snapshot["message"] = (
                f"{report['name']} · {stage} {number}/{total} · 新增 {report['imported']}"
                f" · 复用 {report['linked']} · 失败 {report['failed']}"
            )
            context.report(snapshot)

        def pending():
            # 在等待下一项预取结果前更新阶段。
            for number, index in enumerate(indices, 1):
                context.check_cancelled()
                progress("下载", number)
                yield number, index

        for (number, index), (sticker, path, error) in zip(pending(), downloads, strict=True):
            if error:
                _failure(report, index, error)
                context.check_cancelled()
                continue
            try:
                progress("转换", number)
                ext, data = _convert(context, root / path, cache)
                name = f"{pack['name']}_{index:03d}{ext}"
                output = Path(folder) / name
                output.write_bytes(data)
            except media.MediaError as exc:
                if exc.code == "process_not_drained":
                    raise
                _failure(report, index, exc.code)
                continue
            except OSError:
                _failure(report, index, "workspace_error")
                continue
            item = {
                "client_id": str(index),
                "path": output.relative_to(root).as_posix(),
                "original_name": name,
            }
            if include_tags is True and (emoji := sticker.get("emoji", "").strip()):
                item["tags"] = [emoji]
            items.append(item)
            if len(items) == 20:
                error = _submit(context, submit, report, items)
                if error:
                    for key in [int(item["client_id"]) for item in items] + list(indices[number:]):
                        _failure(report, key, error)
                    return
                items = []
        if items:
            error = _submit(context, submit, report, items)
            if error:
                for item in items:
                    _failure(report, int(item["client_id"]), error)


def import_packs(
    context, names, *, include_tags=False, submit, retry=None, client=None
):
    """导入所选包，重试时传入上次返回的 retry 和相应包名。"""
    if isinstance(names, str) or (retry is not None and not isinstance(retry, dict)):
        raise BotError("invalid_selection")
    selected = {}
    for name in names:
        if not isinstance(name, str) or parse_sets(name) != ([name], []):
            raise BotError("invalid_name")
        selected.setdefault(name.lower(), name)
    totals = dict.fromkeys((*_STATUSES, "failed"), 0)
    packs = []
    retries = {}
    if retry is not None and any(name not in retry for name in selected.values()):
        raise BotError("invalid_retry")
    allocated = _retry_state(retry or {})
    used = set(allocated)
    cache = {}
    with (_client(context) if client is None else nullcontext(client)) as active:
        for name in selected.values():
            context.check_cancelled()
            report = dict.fromkeys(totals, 0)
            entry = (
                retry[name]
                if retry is not None
                else {"digest": "", "folder": "", "indices": []}
            )
            report.update(
                name=name,
                title=name,
                digest=entry["digest"],
                folder=entry["folder"],
                failures=[],
            )
            packs.append(report)
            try:
                pack = active.get_sticker_set(name)
                report["title"] = pack["title"]
                digest = _digest(pack)
                indices = _indices(pack, digest, entry)
                report["digest"] = digest
                if not report["folder"]:
                    report["folder"] = _folder(pack["title"], name, used)
                    allocated[report["folder"].casefold()] = report["folder"]
            except BotError as error:
                _failure(report, None, error.code)
                retries[name] = {
                    key: entry[key] for key in ("folder", "digest", "indices")
                }
            else:
                _import_pack(
                    context, active, pack, indices, report, include_tags, submit, cache
                )
                report["failures"].sort(key=lambda failure: failure["index"])
                if report["failures"]:
                    retries[name] = {
                        "folder": report["folder"],
                        "digest": report["digest"],
                        "indices": [f["index"] for f in report["failures"]],
                    }
            for key in totals:
                totals[key] += report[key]
            context.check_cancelled()
    for entry in retries.values():
        entry["allocated"] = list(allocated.values())
    return {"packs": packs, "totals": totals, "retry": retries}
