import shutil
import sys
from pathlib import Path

import pytest
from ohmymeme_plugin_ai_assistant import client, create_plugin
from ohmymeme_plugin_sdk import (
    Registrar,
    TaskCancelled,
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
            host=dict(host_api="3.1.0", features=[]),
        )
    )
    assert len(info["actions"]) == 8
    result = worker.invoke(
        dict(task_id="test", action="stats", workspace=str(tmp_path))
    )
    assert result["error_code"] == "host_upgrade_required"
