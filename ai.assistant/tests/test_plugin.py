import shutil
import sys
from math import isfinite
from pathlib import Path

import pytest
from ohmymeme_plugin_ai_assistant import client, create_plugin
from ohmymeme_plugin_sdk import (
    Registrar,
    TaskCancelled,
    apply_defaults,
    load_descriptor,
    validate_value,
)
from ohmymeme_plugin_sdk.worker import PluginWorker

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def dispatch(ctx, monkeypatch):
    descriptor = load_descriptor(ROOT)
    registrar = Registrar(descriptor["actions"], events=["import.completed"])
    create_plugin().register(registrar)
    registrar.freeze()
    ctx.fail = set()
    ctx.images = []

    def analyze(settings, data, mime, messages, *, cancelled):
        assert not (ctx.workspace / "preview.jpg").exists()
        ctx.images.append(int(data))
        if int(data) in ctx.fail:
            raise client.ClientError("auth_failed")
        return '{"description":"猫","tags":["喵"]}'

    monkeypatch.setattr(client, "analyze_image", analyze)
    return lambda action, **args: registrar.dispatch(action, ctx, args)


def test_permissions(ctx, dispatch):
    host = ctx._host
    ctx._host = {}
    for name in ("stats", "analyze-batch"):
        assert dispatch(name)["error_code"] == "host_upgrade_required"
    ctx._host = host
    ctx.settings["base_url"] = "https://localhost.example/v1"
    assert dispatch("analyze-batch")["error_code"] == "privacy_confirmation_required"
    assert not ctx.calls
    ctx.settings["privacy_acknowledged"] = True
    assert dispatch("analyze-batch", limit=1)["updated"] == 1


def test_save(ctx, dispatch):
    proxy = {"operation": "set", "value": "https://user:pw@proxy.example"}
    rejected = dispatch("save-settings", proxy_url=proxy)
    assert rejected["ok"] is False and rejected["settings"] is None
    assert rejected["error_code"] == "invalid_proxy_url" and rejected["error"]
    assert "user:pw" not in str(rejected)
    assert (
        dispatch("save-settings", base_url="file:///x")["error_code"]
        == "invalid_base_url"
    )
    assert (
        dispatch("save-settings", proxy_url={"operation": "set", "value": "ftp://bad"})[
            "error_code"
        ]
        == "invalid_proxy_url"
    )
    assert not ctx.calls
    proxy["value"] = "http://user:pw@proxy.example"
    ctx._call = lambda *args, **kwargs: dict(ctx.settings, proxy_url=proxy["value"])
    success = dispatch("save-settings", proxy_url=proxy)
    assert success["ok"] is True and success["error_code"] == success["error"] == ""
    masked = success["settings"]
    assert masked["proxy_url"] == {"configured": True} and "user:pw" not in str(masked)
    schema = next(
        a["result_schema"]
        for a in load_descriptor(ROOT)["actions"]
        if a["id"] == "save-settings"
    )
    for envelope in (success, rejected):
        validate_value(envelope, schema)
        for field in ("ok", "error_code", "error", "settings"):
            partial = envelope.copy()
            del partial[field]
            with pytest.raises(ValueError, match="required"):
                validate_value(partial, schema)
        with pytest.raises(ValueError, match="additional property"):
            validate_value(dict(envelope, unexpected=1), schema)
    assert set(masked) == set(ctx.settings)
    for field in masked:
        partial = masked.copy()
        del partial[field]
        with pytest.raises(ValueError, match="required"):
            validate_value(dict(success, settings=partial), schema)
    for invalid in (
        {"unexpected": 1},
        {"api_key": "secret"},
        {"api_key": {}},
        {"proxy_url": {"configured": True, "value": "secret"}},
    ):
        with pytest.raises(ValueError):
            validate_value(dict(success, settings={**masked, **invalid}), schema)


def test_save_key(ctx, dispatch):
    result = dispatch(
        "save-settings",
        base_url="https://example.org/v1/",
        api_key={"operation": "set", "value": "private"},
    )
    assert result["settings"]["base_url"] == "https://example.org/v1"
    assert result["settings"]["api_key"] == {"configured": True}
    assert "private" not in str(result)


def test_text_consent_setting_default_and_destination_change(ctx, dispatch):
    schema = load_descriptor(ROOT)["settings"]["schema"]
    old = apply_defaults(schema, {"privacy_acknowledged": True})
    assert old["privacy_acknowledged"] is True
    assert old["text_privacy_acknowledged"] is False
    ctx.settings.update(privacy_acknowledged=True, text_privacy_acknowledged=True)
    unchanged = dispatch("save-settings", base_url=ctx.settings["base_url"])["settings"]
    assert unchanged["privacy_acknowledged"] and unchanged["text_privacy_acknowledged"]
    changed = dispatch("save-settings", base_url="https://example.invalid/v1")[
        "settings"
    ]
    assert (
        not changed["privacy_acknowledged"] and not changed["text_privacy_acknowledged"]
    )
    accepted = dispatch(
        "save-settings",
        base_url="https://example.invalid/v1",
        text_privacy_acknowledged=True,
    )["settings"]
    assert (
        accepted["text_privacy_acknowledged"] and not accepted["privacy_acknowledged"]
    )
    ctx.settings["proxy_url"] = "http://old.invalid"
    for operation in (
        {"operation": "clear"},
        {"operation": "set", "value": "http://new.invalid"},
    ):
        changed = dispatch("save-settings", proxy_url=operation)["settings"]
        assert (
            changed["privacy_acknowledged"] and not changed["text_privacy_acknowledged"]
        )
        accepted = dispatch(
            "save-settings", proxy_url=operation, text_privacy_acknowledged=True
        )["settings"]
        assert accepted["text_privacy_acknowledged"]
    kept = dispatch("save-settings", proxy_url={"operation": "keep"})["settings"]
    assert kept["text_privacy_acknowledged"]
    with pytest.raises(ValueError):
        dispatch("save-settings", text_privacy_acknowledged="true")


def test_selection(ctx, dispatch):
    assert dispatch("analyze-selection", meme_ids=[1])["updated"] == 1
    assert (
        dispatch("analyze-selection", meme_ids=[1, 2], collection_id=None)["updated"]
        == 2
    )
    assert dispatch("analyze-selection", meme_ids=[1], force=False)["skipped"] == 1
    item = ctx.patches[0][0]
    assert item["description_mode"] == "if_empty" and item["add_tags"] == ["喵"]
    assert item["expected_file_hash"] == ctx.rows[0]["file_hash"]
    assert sum(s == "notify@1" for s, _, _ in ctx.calls) == 2
    assert not list(ctx.workspace.iterdir())


def test_retry_returns_only_processed_ids(ctx, dispatch):
    ctx.settings["excluded_collection_ids"] = [2]
    result = dispatch("analyze-batch", retry_ids=[1, 2, 999], force=True)
    assert result["processed_ids"] == [1]
    empty = dispatch("analyze-batch", retry_ids=[2, 999], force=True)
    assert empty["processed_ids"] == [] and empty["error_code"] == ""


def test_retry_cancel_progress(ctx, dispatch):
    ctx.fail = {3}

    def stop_after_batch(progress):
        ctx.progress.append(progress)
        ctx.stop = True

    ctx._report = stop_after_batch
    with pytest.raises(TaskCancelled):
        dispatch("analyze-batch", retry_ids=list(range(1, 21)), force=True)
    progress = ctx.progress[-1]
    assert progress["processed_ids"] == list(range(1, 11))
    assert [item["meme_id"] for item in progress["failed_items"]] == [3]


def test_batch(ctx, dispatch):
    ctx.settings["excluded_collection_ids"] = [1]
    ctx.fail = {3}
    ctx.outcomes = {2: "unchanged", 4: "conflict"}
    result = dispatch("analyze-batch", scope="all")
    assert [len(batch) for batch in ctx.patches] == [9, 10, 2]
    assert [p["processed"] for p in ctx.progress] == [10, 20, 22]
    assert result["updated"] == 19 and result["skipped"] == 1
    assert 1 not in ctx.images
    assert dispatch("stats") == dict(
        total=22, missing_description=22, untagged=22, cached=20, error_code=""
    )
    ids = [x["meme_id"] for x in result["failed_items"]]
    assert ids == [3, 4]
    ctx.fail.clear()
    ctx.outcomes.clear()
    assert dispatch("analyze-batch", retry_ids=ids)["updated"] == 2
    assert dispatch("analyze-batch")["skipped"] == 22
    assert dispatch("clear-cache") == dict(cleared=22)


def test_batch_keeps_model_tags_per_image(ctx, dispatch, monkeypatch):
    def analyze(settings, data, mime, messages, *, cancelled):
        tag = "猫" if int(data) == 1 else "狗"
        return '{"description":"不同内容","tags":["' + tag + '"]}'

    monkeypatch.setattr(client, "analyze_image", analyze)
    dispatch("analyze-batch", limit=2, force=True)
    batch = next(items for items in ctx.patches if len(items) == 2)
    assert [(item["meme_id"], item["add_tags"]) for item in batch] == [
        (1, ["猫"]),
        (2, ["狗"]),
    ]


def test_pagination_and_limit(ctx, dispatch):
    ctx.rows = [dict(ctx.rows[0], id=i, file_hash=f"{i:064x}") for i in range(1, 205)]
    assert dispatch("stats")["total"] == 204
    assert dispatch("analyze-batch", limit=1)["updated"] == 1
    assert dispatch("analyze-batch", limit=1)["updated"] == 1
    assert ctx.images == [1, 2]


def test_import(ctx, dispatch):
    event = {"payload": {"imported_ids": [1, 1, 2, 0, False, "3"]}}
    assert dispatch("analyze-imported", event=event)["processed"] == 0 and not ctx.calls
    ctx.settings.update(auto_on_import=True, excluded_collection_ids=[2])
    assert dispatch("analyze-imported", event=event)["updated"] == 1
    assert dispatch("analyze-imported", event=event)["skipped"] == 1
    assert ctx.images == [1] and all(s != "notify@1" for s, _, _ in ctx.calls)


def test_cancel(ctx, dispatch):
    ctx._report = lambda progress: setattr(ctx, "stop", True)
    with pytest.raises(TaskCancelled):
        dispatch("analyze-batch")
    assert len(ctx.patches) == 1 and len(ctx.images) == 10
    assert sum(map(len, ctx.kv.values())) == 10
    assert not list(ctx.workspace.iterdir())


def test_search_query(ctx, dispatch, monkeypatch):
    ctx.rows = [dict(ctx.rows[0], id=i, file_hash=f"{i:064x}") for i in range(1, 205)]
    ctx.rows[0] = dict(ctx.rows[0], tags=["困猫"])
    ctx.rows[1] = dict(ctx.rows[1], description="小猫闭着眼睛打哈欠")
    ctx.rows[2] = dict(ctx.rows[2], tags=["困猫"], collection_ids=[2])
    ctx.rows[202] = dict(ctx.rows[202], tags=["困猫"])
    ctx.rows.insert(1, ctx.rows[0].copy())
    ctx.settings["excluded_collection_ids"] = [2]
    requests = []

    def expand(settings, messages, *, cancelled):
        requests.append(messages)
        return '{"description":"猫咪困倦","tags":["困猫","打哈欠"]}'

    monkeypatch.setattr(client, "analyze_query", expand)
    result = dispatch(
        "search-library", version=1, query="想睡觉了", image_id=0, limit=3
    )
    assert result["version"] == 1 and result["error_code"] == ""
    assert [hit["id"] for hit in result["hits"]] == [1, 203, 2]
    assert all(isfinite(hit["score"]) and hit["score"] > 0 for hit in result["hits"])
    assert requests[0][-1] == dict(role="user", content="想睡觉了")
    assert "小猫闭着眼睛打哈欠" not in str(requests)
    assert len(requests) == 1 and not ctx.images
    assert all(s == "library@1" and m == "query" for s, m, _ in ctx.calls)
    assert len([args for _, _, args in ctx.calls if "after_id" in args]) == 2
    assert all(args["exclude_collection_ids"] == [2] for _, _, args in ctx.calls)
    assert not ctx.patches and not ctx.kv


def test_search_image(ctx, dispatch):
    ctx.settings["excluded_collection_ids"] = [2]
    ctx.rows[1]["tags"] = ["喵"]
    ctx.rows[2]["description"] = "猫"
    ctx.rows[3]["tags"] = ["喵"]
    result = dispatch("search-library", version=1, query="", image_id=1, limit=1)
    assert result["error_code"] == ""
    assert [hit["id"] for hit in result["hits"]] == [4]
    assert ctx.images == [1] and not list(ctx.workspace.iterdir())
    assert not ctx.patches and not ctx.kv
    for source in (2, 999):
        result = dispatch(
            "search-library", version=1, query="", image_id=source, limit=1
        )
        assert result["error_code"] == "image_unavailable" and not result["hits"]
    assert ctx.images == [1]
    assert all(m in ("query", "export_preview") for _, m, _ in ctx.calls)


def test_search_privacy_and_input(ctx, dispatch, monkeypatch):
    ctx.settings["base_url"] = "https://example.invalid/v1"
    monkeypatch.setattr(
        client, "analyze_query", lambda *a, **kw: pytest.fail("sent query")
    )
    for query, image_id, code in (
        ("hello", 0, "text_confirmation_required"),
        ("", 1, "privacy_confirmation_required"),
    ):
        result = dispatch(
            "search-library", version=1, query=query, image_id=image_id, limit=1
        )
        assert result["error_code"] == code
    for query, image_id in (("", 0), ("  ", 0), ("hello", 1), (" ", 1)):
        result = dispatch(
            "search-library", version=1, query=query, image_id=image_id, limit=1
        )
        assert result["error_code"] == "invalid_search_input"
    for kwargs in (
        {"query": "x" * 501},
        {"image_id": True},
        {"limit": 0},
        {"limit": 101},
        {"version": 2},
    ):
        args = dict(version=1, query="hello", image_id=0, limit=1)
        args.update(kwargs)
        with pytest.raises(ValueError):
            dispatch("search-library", **args)
    assert not ctx.calls and not ctx.images


def test_search_independent_consents(ctx, dispatch, monkeypatch):
    ctx.settings.update(
        base_url="https://example.invalid/v1", privacy_acknowledged=True
    )
    requests = []

    def expand(*args, **kwargs):
        requests.append(True)
        return '{"tags":["猫"]}'

    monkeypatch.setattr(client, "analyze_query", expand)
    args = dict(version=1, query="猫", image_id=0, limit=1)
    assert (
        dispatch("search-library", **args)["error_code"] == "text_confirmation_required"
    )
    assert not requests and not ctx.calls
    ctx.settings.update(privacy_acknowledged=False, text_privacy_acknowledged=True)
    assert dispatch("search-library", **args)["error_code"] == ""
    assert requests == [True] and not ctx.images
    assert (
        dispatch("search-library", version=1, query="", image_id=1, limit=1)[
            "error_code"
        ]
        == "privacy_confirmation_required"
    )
    ctx.settings.update(
        base_url="http://localhost:11434/v1",
        proxy_url="http://proxy.invalid",
        text_privacy_acknowledged=False,
    )
    assert (
        dispatch("search-library", **args)["error_code"] == "text_confirmation_required"
    )
    assert requests == [True]


def test_search_cancellation_and_error(ctx, dispatch, monkeypatch):
    def fail(*args, **kwargs):
        raise client.ClientError("credential-secret")

    monkeypatch.setattr(client, "analyze_query", fail)
    args = dict(version=1, query="hello", image_id=0, limit=1)
    assert dispatch("search-library", **args) == dict(
        version=1, hits=[], error_code="inference_failed"
    )

    def stop(*args, **kwargs):
        ctx.stop = True
        return '{"tags":["hello"]}'

    monkeypatch.setattr(client, "analyze_query", stop)
    with pytest.raises(TaskCancelled):
        dispatch("search-library", **args)
    assert not ctx.calls


def test_search_rechecks_exclusions(ctx, dispatch):
    ctx.settings["excluded_collection_ids"] = [99]
    call = ctx._call

    def move_before_inference(service, method, args, **kwargs):
        result = call(service, method, args, **kwargs)
        if method == "export_preview":
            ctx.rows[0]["collection_ids"] = [99]
        return result

    ctx._call = move_before_inference
    result = dispatch("search-library", version=1, query="", image_id=1, limit=1)
    assert result["error_code"] == "image_unavailable" and not ctx.images
    assert not list(ctx.workspace.iterdir())


def test_search_rechecks_result_and_fills_limit(ctx, dispatch, monkeypatch):
    ctx.settings["excluded_collection_ids"] = [99]
    ctx.rows[0]["tags"] = ctx.rows[1]["tags"] = ["困猫"]
    monkeypatch.setattr(client, "analyze_query", lambda *a, **kw: '{"tags":["困猫"]}')
    call = ctx._call

    def move_after_scan(service, method, args, **kwargs):
        result = call(service, method, args, **kwargs)
        if method == "query" and "after_id" in args:
            ctx.rows[0] = dict(ctx.rows[0], collection_ids=[99])
        return result

    ctx._call = move_after_scan
    result = dispatch("search-library", version=1, query="困猫", image_id=0, limit=1)
    assert result["error_code"] == "" and [hit["id"] for hit in result["hits"]] == [2]


def test_search_final_batch_rechecks_earlier_hits(ctx, dispatch, monkeypatch):
    ctx.settings["excluded_collection_ids"] = [99]
    for row in ctx.rows[:4]:
        row["tags"] = ["困猫"]
    monkeypatch.setattr(client, "analyze_query", lambda *a, **kw: '{"tags":["困猫"]}')
    call = ctx._call

    def move_during_fill(service, method, args, **kwargs):
        if method == "query" and args.get("ids") == [1, 2]:
            ctx.rows[1]["collection_ids"] = [99]
        elif method == "query" and args.get("ids") == [3, 4]:
            ctx.rows[0]["collection_ids"] = [99]
        return call(service, method, args, **kwargs)

    ctx._call = move_during_fill
    result = dispatch("search-library", version=1, query="困猫", image_id=0, limit=2)
    assert result["error_code"] == "" and [hit["id"] for hit in result["hits"]] == [3]
    assert [args["ids"] for _, _, args in ctx.calls if "ids" in args] == [
        [1, 2],
        [3, 4],
        [1, 3],
    ]


@pytest.mark.parametrize(
    "emoji", ["😺", "👩🏽‍💻", "#️⃣", "1️⃣", "🇨🇳", "‼️", "↔️", "ℹ️", "🏽"]
)
def test_search_exact_emoji(ctx, dispatch, monkeypatch, emoji):
    ctx.rows[0]["tags"] = [emoji]
    ctx.rows[1]["tags"] = [emoji + "!"]
    ctx.rows[2]["tags"] = ["!"]
    ctx.rows[3]["tags"] = ["😹"]
    monkeypatch.setattr(client, "analyze_query", lambda *a, **kw: '{"tags":[]}')
    result = dispatch("search-library", version=1, query=emoji, image_id=0, limit=10)
    assert result["error_code"] == "" and [hit["id"] for hit in result["hits"]] == [1]
    monkeypatch.setattr(client, "analyze_query", lambda *a, **kw: '{"tags":["!"]}')
    result = dispatch("search-library", version=1, query="!", image_id=0, limit=10)
    assert not result["hits"]


def test_search_cancel_during_pagination(ctx, dispatch, monkeypatch):
    ctx.rows = [dict(ctx.rows[0], id=i) for i in range(1, 205)]
    monkeypatch.setattr(client, "analyze_query", lambda *a, **kw: '{"tags":["猫"]}')
    call = ctx._call

    def stop_after_page(service, method, args, **kwargs):
        result = call(service, method, args, **kwargs)
        ctx.stop = True
        return result

    ctx._call = stop_after_page
    with pytest.raises(TaskCancelled):
        dispatch("search-library", version=1, query="猫", image_id=0, limit=1)
    assert len(ctx.calls) == 1 and ctx.calls[0][2]["after_id"] == 0


def test_worker(tmp_path, monkeypatch):
    package = tmp_path / "package"
    shutil.copytree(
        ROOT, package, ignore=shutil.ignore_patterns("tests", "__pycache__")
    )
    payload = package / "payloads/py3-none-any"
    site = payload / "site-packages"
    shutil.copytree(package / "src", site)
    monkeypatch.syspath_prepend(str(site))
    for key in list(sys.modules):
        if key.split(".")[0] == "ohmymeme_plugin_ai_assistant":
            monkeypatch.delitem(sys.modules, key)
    worker = PluginWorker("ai.assistant", package, payload, 1)
    info = worker.initialize(
        dict(
            protocol_version=3,
            plugin_id="ai.assistant",
            generation=1,
            host=dict(host_api="3.2.0", features=[]),
        )
    )
    assert len(info["actions"]) == 9
    notifications = []
    worker.channel = type(
        "Channel",
        (),
        {"notify": lambda self, method, params: notifications.append((method, params))},
    )()
    result = worker.invoke(
        dict(task_id="test", action="stats", workspace=str(tmp_path))
    )
    assert result["error_code"] == "host_upgrade_required"
    assert notifications[0] == (
        "log", {"task_id": "test", "level": "info", "message": "读取统计 开始"}
    )
    assert notifications[-1] == (
        "log", {"task_id": "test", "level": "info", "message": "读取统计 完成"}
    )
