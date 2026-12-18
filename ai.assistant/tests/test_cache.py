import pytest
from ohmymeme_plugin_ai_assistant import cache
from ohmymeme_plugin_sdk import TaskCancelled


def test_buckets(ctx):
    ctx.kv["other"] = 1
    sig = cache.cache_signature(ctx.settings)
    hashes = [f"{i:04x}"[::-1] for i in range(1200)] + ["unknown"]
    cache.record_batch(ctx, hashes, sig)
    assert set(ctx.kv) == {
        "other",
        "cache:v1:other",
        *("cache:v1:" + c for c in "0123456789abcdef"),
    }
    assert cache.count_cached(ctx) == 1201
    assert cache.has_cached(ctx, hashes[0], sig)
    for key in ("model", "custom_prompt", "language", "include_ocr"):
        changed = cache.cache_signature({**ctx.settings, key: "new"})
        assert not cache.has_cached(ctx, hashes[0], changed)
    assert cache.clear_all(ctx) == 1201
    assert ctx.kv == {"other": 1}


def test_policy_signature(ctx):
    original = cache.cache_signature(ctx.settings)
    assert cache.cache_signature(dict(ctx.settings, write_mode="replace")) != original
    assert cache.cache_signature(dict(ctx.settings, max_tags=9)) != original


def test_broken_buckets(ctx):
    messages = []
    ctx._log = lambda level, message: messages.append(message)
    ctx.kv["cache:v1:0"] = {"bad": "broken"}
    call = ctx._call

    def unreliable(service, method, args, **kwargs):
        if (method, args["key"][-1]) in {("get", "1"), ("put", "2"), ("delete", "3")}:
            raise ValueError("private")
        return call(service, method, args, **kwargs)

    ctx._call = unreliable
    assert not cache.record_batch(ctx, ["0a", "1a", "2a", "3a", "4a"], "sig")
    assert not cache.has_cached(ctx, "0a", "sig")
    assert cache.has_cached(ctx, "4a", "sig")
    assert cache.count_cached(ctx) == 2
    assert cache.clear_all(ctx) == 1
    assert ctx.kv["cache:v1:0"] == {"bad": "broken"}
    assert cache.count_cached(ctx) == 1
    assert messages and "private" not in str(messages)


@pytest.mark.parametrize("operation", ["get", "put", "delete"])
def test_cancel_bucket(ctx, operation):
    cache.record_batch(ctx, ["0a"], "sig")
    call = ctx._call

    def cancel(service, method, args, **kwargs):
        if method == operation:
            raise TaskCancelled()
        return call(service, method, args, **kwargs)

    ctx._call = cancel
    with pytest.raises(TaskCancelled):
        if operation == "put":
            cache.record_batch(ctx, ["0b"], "sig")
        else:
            cache.clear_all(ctx)
