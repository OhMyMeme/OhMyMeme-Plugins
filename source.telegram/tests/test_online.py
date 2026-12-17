import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT.parents[1] / "packages/plugin-sdk/src"))

from ohmymeme_plugin_sdk import TaskCancelled  # noqa: E402
from ohmymeme_plugin_telegram import online  # noqa: E402


class OnlineTests(unittest.TestCase):
    def setUp(self):
        # 每例使用独立工作区、真实透明 PNG、合成下载与回执。
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = {"bot_token": "123:private", "proxy_url": "http://u:pwd@proxy"}
        self.context = Mock(workspace=self.root, settings=self.settings)
        self.factory = self.enterContext(patch.object(online, "BotClient"))
        self.api = self.factory.return_value.__enter__.return_value
        self.api.get_sticker_set.side_effect = self.get_pack
        self.api.download_ordered.side_effect = self.download
        with io.BytesIO() as data, Image.new("RGBA", (5, 2), (2, 5, 7, 100)) as image:
            image.save(data, format="PNG")
            self.png = data.getvalue()
        self.packs = {"A": [1, 2, 3], "B": [4, 3, 5]}
        self.payloads = {}
        self.batches = []
        self.statuses = {}
        self.downloaded = []
        self.closed = 0

    def get_pack(self, name):
        # 不同包的序号独立，内容允许跨包重复。
        if name not in self.packs:
            raise online.BotError("request_failed")
        return {
            "name": name,
            "title": "包" + name,
            "stickers": [
                {
                    "file_id": f"secret-id-{n}",
                    "emoji": "\U0001f469\u200d\U0001f467" if n == 1 else "",
                }
                for n in self.packs[name]
            ],
        }

    def download(self, stickers):
        # 下载后缀故意与实际内容不同，确保以字节识别格式。
        try:
            for sticker in stickers:
                number = int(sticker["file_id"].split("-")[-1])
                self.downloaded.append(number)
                data = self.payloads.get(number, self.png)
                if data is None:
                    yield sticker, "", "network_error"
                else:
                    path = self.root / "raw.webp"
                    path.write_bytes(data)
                    yield sticker, path.name, ""
        finally:
            self.closed += 1

    def submit(self, name, title, items):
        # 提交时验证原始字节及路径，回执刻意倒序。
        self.batches.append((name, title, items))
        results = []
        for item in items:
            path = self.root / item["path"]
            self.assertFalse(Path(item["path"]).is_absolute())
            self.assertTrue(path.is_relative_to(self.root))
            self.assertEqual(path.read_bytes(), self.png)
            self.assertEqual(path.suffix, ".png")
            self.assertEqual(path.name, item["original_name"])
            key = item["client_id"]
            results.append(
                {"client_id": key, "status": self.statuses.get((name, key), "imported")}
            )
        return {"results": results[::-1]}

    def test_folder_collision_preserves_original_titles_across_batches(self):
        # 远端同名包不得写入同一目录，多批提交使用同一名称。
        self.packs["B"] = list(range(21))
        self.api.get_sticker_set.side_effect = lambda name: {
            **self.get_pack(name),
            "title": "../同名:包. ",
        }
        report = online.import_packs(self.context, ["A", "B"], submit=self.submit)
        self.assertEqual(
            [b[1] for b in self.batches], ["_同名_包", "_同名_包-B", "_同名_包-B"]
        )
        self.assertEqual(report["packs"][1]["title"], "../同名:包. ")

    def test_portable_folders(self):
        # 文件系统保留名、规范化重名和多字节长度。
        used = set()
        for name in ("CON.txt", "Lpt1", "THUMBNAILS"):
            self.assertEqual(online._folder(name, "Pack", used), "_" + name)
        self.assertEqual(online._folder("...", "Pack", used), "Pack")
        self.assertEqual(online._folder("pack", "Other", used), "pack-Other")
        for name in ("A", "B"):
            folder = online._folder("\U00020000" * 90, name, used)
            self.assertLessEqual(len(folder), 64)
            self.assertLessEqual(len(folder.encode()), 255)
        self.assertTrue(folder.endswith("-B"))

    def test_retry_preserves_collision_and_indices_after_fetch_failure(self):
        self.api.get_sticker_set.side_effect = lambda name: {
            **self.get_pack(name),
            "title": "标题",
        }
        self.payloads[5] = None
        first = online.import_packs(self.context, ["C", "A", "B"], submit=self.submit)
        retry = json.loads(json.dumps(first["retry"]))
        self.assertEqual(retry["B"]["folder"], "标题-B")
        self.assertEqual(retry["B"]["indices"], [3])
        self.assertEqual(retry["C"]["indices"], [])
        self.assertEqual(retry["C"]["allocated"], ["标题", "标题-B"])
        self.packs.pop("B")
        failed = online.import_packs(
            self.context, ["B"], submit=self.submit, retry=retry
        )
        self.assertEqual(failed["retry"]["B"], retry["B"])
        self.packs["B"] = [4, 5, 3]
        changed = online.import_packs(
            self.context, ["B"], submit=self.submit, retry=failed["retry"]
        )
        self.assertEqual(changed["retry"], failed["retry"])
        self.assertEqual(changed["packs"][0]["failures"][0]["code"], "pack_changed")
        self.packs["B"] = [4, 3, 5]
        self.payloads.clear()
        self.downloaded.clear()
        done = online.import_packs(
            self.context, ["B"], submit=self.submit, retry=changed["retry"]
        )
        self.assertEqual(done["retry"], {})
        self.assertEqual(self.downloaded, [5])
        self.assertEqual(self.batches[-1][1], "标题-B")
        self.assertEqual(self.batches[-1][2][0]["client_id"], "3")
        self.packs["C"] = [6, 7]
        recovered = online.import_packs(
            self.context, ["C"], submit=self.submit, retry={"C": retry["C"]}
        )
        self.assertEqual(recovered["packs"][0]["folder"], "标题-C")
        self.assertEqual(recovered["totals"]["imported"], 2)

    def test_retry_rejects_invalid_directory_segments(self):
        self.payloads[2] = None
        retry = online.import_packs(self.context, ["A"], submit=self.submit)["retry"]
        for bad in ("../a", "a/b", "a\\b", "CON", "thumbnails", "a.", "", "a" * 65):
            retry["A"].update(folder=bad, allocated=[bad])
            with self.assertRaisesRegex(online.BotError, "invalid_retry"):
                online.import_packs(
                    self.context, ["A"], submit=self.submit, retry=retry
                )
        self.api.get_sticker_set.assert_called_once_with("A")

    def test_preview_uses_snapshot(self):
        result = online.preview(self.context, "A\nB")
        self.factory.assert_called_once_with(
            "123:private", self.context, proxy="http://u:pwd@proxy"
        )
        self.api.preview.assert_called_once_with("A\nB")
        self.assertIs(result, self.api.preview.return_value)

    def test_batches_order_counts_and_no_default_tags(self):
        self.packs["A"] = list(range(1, 43))
        self.statuses = {
            ("B", "2"): "linked",
            ("B", "3"): "already_member",
            ("A", "21"): "rejected",
        }
        result = online.import_packs(self.context, ["A", "a", "B"], submit=self.submit)
        messages = [call.args[0].get("message", "") for call in self.context.report.call_args_list]
        self.assertTrue(any("下载 1/42" in message for message in messages))
        self.assertTrue(any("转换 21/42 · 新增 20" in message for message in messages))
        self.assertEqual(
            [(n, t, len(items)) for n, t, items in self.batches],
            [("A", "包A", 20), ("A", "包A", 20), ("A", "包A", 2), ("B", "包B", 3)],
        )
        items = [item for _, _, batch in self.batches for item in batch]
        self.assertEqual(
            [i["client_id"] for i in items], [str(n) for n in [*range(1, 43), 1, 2, 3]]
        )
        self.assertTrue(all("tags" not in item for item in items))
        self.assertEqual(
            result["totals"],
            dict(imported=42, linked=1, already_member=1, rejected=1, failed=0),
        )
        self.assertEqual(
            result["packs"][0]["failures"], [{"index": 21, "code": "rejected"}]
        )
        self.context.resolve_path.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_partial_failure_retry_and_changed_pack(self):
        self.payloads = {2: None, 3: b"broken"}
        result = online.import_packs(
            self.context, ["Missing", "A"], include_tags=True, submit=self.submit
        )
        self.assertEqual(result["totals"]["failed"], 3)
        self.assertEqual(
            result["packs"][1]["failures"],
            [
                {"index": 2, "code": "network_error"},
                {"index": 3, "code": "unsupported_media"},
            ],
        )
        self.assertEqual(self.batches[0][2][0]["tags"], ["\U0001f469\u200d\U0001f467"])
        for value in ("secret-id", *self.settings.values()):
            self.assertNotIn(
                value, json.dumps(result) + str(self.context.report.call_args_list)
            )
        retry = result["retry"]
        self.payloads.clear()
        self.downloaded.clear()
        self.packs["A"].reverse()
        changed = online.import_packs(
            self.context, ["A"], submit=self.submit, retry=retry
        )
        self.assertEqual(changed["packs"][0]["failures"][0]["code"], "pack_changed")
        self.assertFalse(self.downloaded)
        self.packs["A"].reverse()
        done = online.import_packs(
            self.context, ["A"], include_tags=True, submit=self.submit, retry=retry
        )
        self.assertEqual(self.downloaded, [2, 3])
        self.assertEqual([i["client_id"] for i in self.batches[-1][2]], ["2", "3"])
        self.assertTrue(all("tags" not in item for item in self.batches[-1][2]))
        self.assertEqual(done["retry"], {})

    def test_webm_grant_and_conversion_options(self):
        self.payloads[2] = b"\x1a\x45\xdf\xa3test"
        self.settings.update(ffmpeg_path="grant", output_format="gif", quality="high")
        self.context.resolve_path.return_value = "explicit-tool"
        with patch.object(online.media, "check_ffmpeg") as check, patch.object(
            online.media, "convert_media", return_value=(".png", self.png)
        ) as convert:
            self.payloads[4] = self.payloads[2]
            online.import_packs(self.context, ["A", "B"], submit=self.submit)
        check.assert_called_once_with(
            "explicit-tool", check_cancelled=self.context.check_cancelled
        )
        self.context.resolve_path.assert_called_once_with("grant", "execute")
        self.assertEqual(
            [c.kwargs["ffmpeg_path"] for c in convert.call_args_list],
            [None, "explicit-tool", None, "explicit-tool", None, None],
        )
        self.assertEqual(convert.call_args.kwargs["quality"], "high")
        self.assertEqual(convert.call_args.kwargs["output_format"], "gif")
        self.context.resolve_path.side_effect = ValueError("secret")
        result = online.import_packs(self.context, ["A"], submit=self.submit)
        self.assertEqual(
            result["packs"][0]["failures"], [{"index": 2, "code": "no_ffmpeg"}]
        )
        self.assertEqual(result["totals"]["imported"], 2)

    def test_probe_failure_cached_only_for_task_and_undrained_propagates(self):
        self.payloads[2] = self.payloads[4] = b"\x1a\x45\xdf\xa3test"
        self.settings["ffmpeg_path"] = "grant"
        self.context.resolve_path.return_value = "explicit-tool"
        error = online.media.MediaError("process_not_drained")
        error.process = Mock()
        with patch.object(
            online.media,
            "check_ffmpeg",
            side_effect=[
                online.media.MediaError("ffmpeg_unsupported"),
                error,
                TaskCancelled(),
            ],
        ) as probe:
            report = online.import_packs(self.context, ["A", "B"], submit=self.submit)
            self.assertEqual(report["totals"]["failed"], 2)
            self.assertEqual(report["totals"]["imported"], 4)
            probe.assert_called_once()
            with self.assertRaises(online.media.MediaError) as caught:
                online.import_packs(self.context, ["A"], submit=self.submit)
            self.assertIs(caught.exception, error)
            with self.assertRaises(TaskCancelled):
                online.import_packs(self.context, ["B"], submit=self.submit)
        self.assertEqual(self.context.resolve_path.call_count, 3)
        self.assertFalse(list(self.root.iterdir()))

    def test_cancel_and_undrained_handle(self):
        error = online.media.MediaError("process_not_drained")
        error.process = Mock()
        error.workspace = self.root / "keep"
        error.workspace.mkdir()
        for exc in (TaskCancelled(), error):
            with patch.object(
                online.media, "convert_media", side_effect=[(".png", self.png), exc]
            ):
                with self.assertRaises(type(exc)) as caught:
                    online.import_packs(self.context, ["A"], submit=self.submit)
            self.assertIs(caught.exception, exc)
            self.assertEqual(list(self.root.iterdir()), [error.workspace])
        self.assertEqual(self.closed, 2)
        self.assertFalse(self.batches)

    def test_failed_second_batch_preserves_identity_and_unsubmitted_indices(self):
        # 第二批失败后保留已确认结果，并停止向身份不明的目标继续提交。
        self.packs["A"] = list(range(1, 43))
        batch = {"name": "batch", "groups": {}}
        self.context.call.side_effect = [
            {"batch_token": "parent", "collection_token": "child",
             "collection_path": ["batch-2", "包A"], "results": [
                 {"client_id": str(i), "meme_id": i, "status": "imported"}
                 for i in range(20, 0, -1)
             ]},
            online.RpcError("collection_changed", "private"),
        ]
        result = online.import_packs(
            self.context, ["A"], submit=lambda *args: online.submit_group(self.context, batch, *args)
        )
        self.assertEqual(result["totals"]["imported"], 20)
        self.assertEqual(result["retry"]["A"]["indices"], list(range(21, 43)))
        self.assertEqual(self.context.call.call_args.args[2]["collection_token"], "child")
        self.assertEqual(batch["name"], "batch-2")
        self.assertNotIn("private", json.dumps(result))
        self.assertFalse(list(self.root.iterdir()))

    def test_rejected_batch_and_invalid_receipts_do_not_replace_identity(self):
        # 全拒绝允许空身份，成功回执必须持有原令牌和有效图库 ID。
        batch = {"name": "batch", "groups": {}}
        items = [{"client_id": "1"}]
        call = self.context.call
        call.return_value = {"results": [{"client_id": "1", "status": "rejected"}]}
        self.assertIsNotNone(online.submit_group(self.context, batch, "A", "a", items))
        self.assertEqual(batch, {"name": "batch", "groups": {}})
        batch.update(batch_token="parent", groups={"A": "child"})
        for parent, child, mid in [("", "child", 1), ("other", "child", 1),
                                   ("parent", "", 1), ("parent", "other", 1),
                                   ("parent", "child", True), ("parent", "child", 0)]:
            call.return_value = {
                "collection_path": ["batch", "a"], "batch_token": parent,
                "collection_token": child,
                "results": [{"client_id": "1", "status": "linked", "meme_id": mid}],
            }
            self.assertIsNone(online.submit_group(self.context, batch, "A", "a", items))
            self.assertEqual((batch["batch_token"], batch["groups"]["A"]), ("parent", "child"))

    def test_ambiguous_receipt_is_not_success(self):
        submit = Mock(
            return_value={
                "results": [
                    {"client_id": "1", "status": "imported"},
                    {"client_id": "1", "status": "linked"},
                    {"client_id": "2", "status": "secret-id"},
                ]
            }
        )
        result = online.import_packs(self.context, ["A"], submit=submit)
        self.assertEqual(result["totals"]["failed"], 3)
        self.assertNotIn("secret-id", json.dumps(result))
        self.assertFalse(list(self.root.iterdir()))
