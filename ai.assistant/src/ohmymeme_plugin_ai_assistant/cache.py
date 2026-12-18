import hashlib
import json
import time
from collections import defaultdict

from ohmymeme_plugin_sdk import TaskCancelled

HEX = "0123456789abcdef"
KEYS = ["cache:v1:" + c for c in (*HEX, "other")]


# 不将密钥、代理或图片写入缓存。
def cache_signature(settings):
    fields = (
        "model",
        "language",
        "include_ocr",
        "custom_prompt",
        "max_tags",
        "write_mode",
        "image_max_edge",
        "animated_grid",
        "base_url",
    )
    data = json.dumps([settings.get(k) for k in fields]).encode()
    return hashlib.sha256(data).hexdigest()[:16]


# 哈希首字符决定分桶。
def _key(file_hash):
    head = file_hash[:1].lower()
    return "cache:v1:" + (head if head and head in HEX else "other")


# 存储失败只影响当前桶，日志不包含异常内容和哈希。
def _storage(ctx, key, method, **args):
    try:
        result = ctx.call("storage@1", method, {"key": key, **args})
        if method == "put":
            if result["ok"] is not True:
                raise ValueError
            return True
        if method == "delete":
            return result["deleted"]
        bucket = result["value"]
        if bucket is None and not result.get("found"):
            return {}
        if not isinstance(bucket, dict) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("sig"), str)
            or type(item.get("ts")) is not int
            for item in bucket.values()
        ):
            raise ValueError
        return bucket
    except TaskCancelled:
        raise
    except Exception:
        ctx.log("warning", f"缓存桶 {key} 操作 {method} 失败，已跳过。")
        return None


# 读取失败不能当作空桶写回。
def _read(ctx, key):
    return _storage(ctx, key, "get")


# 同一图片只有最近一次成功的配置有效。
def has_cached(ctx, file_hash, sig, buckets=None):
    key = _key(file_hash)
    if buckets is None:
        buckets = {}
    if key not in buckets:
        buckets[key] = _read(ctx, key) or {}
    return buckets[key].get(file_hash, {}).get("sig") == sig


# 每桶最多 4000 条 SHA-256 记录，为 10 MiB 总配额留余量。
def record_batch(ctx, entries, sig):
    changes = defaultdict(dict)
    complete = True
    for file_hash in entries:
        changes[_key(file_hash)][file_hash] = {"sig": sig, "ts": int(time.time())}
    for key, updates in changes.items():
        bucket = _read(ctx, key)
        if bucket is None:
            complete = False
            continue
        bucket.update(updates)
        if len(bucket) > 4000:
            bucket = dict(
                sorted(bucket.items(), key=lambda item: item[1]["ts"])[-4000:]
            )
        if not _storage(ctx, key, "put", value=bucket):
            complete = False
    return complete


# 总缓存条目数，含旧配置。
def count_cached(ctx):
    return sum(len(_read(ctx, key) or {}) for key in KEYS)


# 仅删除本版本拥有的桶。
def clear_all(ctx):
    cleared = 0
    for key in KEYS:
        bucket = _read(ctx, key)
        if bucket and _storage(ctx, key, "delete"):
            cleared += len(bucket)
    return cleared
