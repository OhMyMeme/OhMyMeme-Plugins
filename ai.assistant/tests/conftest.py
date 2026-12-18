import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT.parents[1] / "packages/plugin-sdk/src")]


@pytest.fixture
def ctx(tmp_path):
    from ohmymeme_plugin_sdk import PluginContext, apply_defaults, load_descriptor

    def call(service, method, args, timeout=None):
        context.calls.append((service, method, args))
        if service == "storage@1":
            key = args["key"]
            if method == "get":
                return dict(value=context.kv.get(key))
            if method == "put":
                context.kv[key] = args["value"]
                return dict(ok=True)
            return dict(deleted=context.kv.pop(key, None) is not None)
        if method == "query":
            rows = [
                r
                for r in context.rows
                if not set(r["collection_ids"]).intersection(
                    args["exclude_collection_ids"]
                )
            ]
            if "ids" in args:
                return dict(items=[r for r in rows if r["id"] in args["ids"]])
            rows = [
                r
                for r in rows
                if r["id"] > args["after_id"]
                and not (args.get("missing_description") and r["description"])
                and not (args.get("untagged") and r["tags"])
            ]
            selected = rows[: args["limit"]]
            more = len(rows) > len(selected)
            return dict(
                items=selected,
                has_more=more,
                next_after_id=selected[-1]["id"] if more else None,
            )
        if method == "export_preview":
            (tmp_path / "preview.jpg").write_bytes(str(args["meme_id"]).encode())
            return dict(
                path="preview.jpg", mime_type="image/jpeg", frame_count=1, grid=False
            )
        if method == "patch_metadata":
            context.patches.append(args["items"])
            return dict(
                results=[
                    dict(
                        meme_id=p["meme_id"],
                        status=context.outcomes.get(p["meme_id"], "updated"),
                    )
                    for p in args["items"]
                ]
            )
        if method == "patch":
            values = dict(context.settings, **args["patch"])
            for key in ("api_key", "proxy_url"):
                change = args["patch"].get(key, {"operation": "keep"})
                configured = (
                    bool(context.settings[key])
                    if change["operation"] == "keep"
                    else change["operation"] == "set"
                )
                values[key] = {"configured": configured}
            return values
        if method == "show":
            return True
        raise AssertionError(method)

    features = [
        "library@1/" + key for key in ("query", "export_preview", "patch_metadata")
    ] + ["notify@1"]
    context = PluginContext(
        "job",
        call,
        report=lambda p: context.progress.append(p),
        cancelled=lambda: context.stop,
        uses=["library@1", "storage@1", "config@1", "notify@1"],
        host={"features": features},
    )
    context.settings = apply_defaults(
        load_descriptor(ROOT)["settings"]["schema"],
        {"base_url": "http://127.0.0.1:11434/v1"},
    )
    context.stop = False
    context.workspace = tmp_path
    context.kv = {}
    context.outcomes = {}
    context.calls = []
    context.progress = []
    context.patches = []
    context.rows = [
        dict(
            id=i,
            file_hash=f"{i:064x}",
            filename=f"{i}.jpg",
            name="",
            tags=[],
            description="",
            collection_ids=[i],
        )
        for i in range(1, 24)
    ]
    return context
