import json
import sys
import tempfile
import traceback
import unittest
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, current_thread
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT.parents[1] / "packages/plugin-sdk/src"))

from ohmymeme_plugin_sdk import TaskCancelled  # noqa: E402
from ohmymeme_plugin_telegram import bot  # noqa: E402


class Response:
    # 模拟原始 HTTP 分块流。
    def __init__(self, *chunks, status=200, **headers):
        self.status_code = status
        self.headers = headers
        self.chunks = chunks
        self.closed = False

    # 支持中途断流。
    def iter_raw(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    # 记录提前退出时是否释放连接。
    def close(self):
        self.closed = True


def ok(**result):
    # 合成 Bot API 信封。
    return Response(json.dumps({"ok": True, "result": result}).encode())


class BotTests(unittest.TestCase):
    # 每例独立工作区、网络桩和单调时钟。
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.context = Mock(workspace=self.root)
        self.client = Mock()
        self.token = "123:secret-token"
        self.bot = bot.BotClient(self.token, self.context, client=self.client)
        self.clock = self.enterContext(patch.object(bot, "time"))
        self.now = 0
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance

    # 按实际指定间隔推进虚拟时间。
    def advance(self, seconds):
        self.assertLessEqual(seconds, 0.1)
        self.now += seconds

    def test_names_and_invalid_lines(self):
        names, invalid = bot.parse_sets(
            " Cats \n\nt.me/addstickers/cats\nhttps://telegram.me/addstickers/Dogs_2/\n"
            "tg://addstickers?set=Birds\nhttps://t.me/addstickers/More\n"
            "https://t.me.example/addstickers/no\ntg://addstickers?set=x&set=y\n"
            "a/b\nhttps://evil@t.me/addstickers/Bad\n" + "a" * 65
        )
        self.assertEqual(names, ["Cats", "Dogs_2", "Birds", "More"])
        self.assertEqual(invalid, [7, 8, 9, 10, 11])

    def test_order_metadata_and_workspace(self):
        family = "\U0001f469\u200d\U0001f467"
        items = [
            {"file_id": "a", "emoji": family, "is_video": True},
            {"file_id": "b", "is_animated": True},
            {"file_id": "a", "file_size": 3},
        ]
        replies = [ok(title=" 猫 ", stickers=items), ok(stickers=[])]
        for _ in items:
            replies.extend(
                [
                    ok(file_path="stickers/file_2.bin", file_size=3),
                    Response(b"a", b"bc"),
                ]
            )
        self.client.get.side_effect = replies
        with self.bot as api:
            pack = api.get_sticker_set("First")
            self.assertEqual(pack["title"], "猫")
            self.assertEqual(api.get_sticker_set("Other")["title"], "Other")
            self.assertEqual(pack["stickers"][0]["emoji"], family)
            paths = [self.root / api.download(item) for item in pack["stickers"]]
        self.assertEqual([p.suffix for p in paths], [".webm", ".tgs", ".webp"])
        self.assertTrue(
            all(p.parent == self.root and p.read_bytes() == b"abc" for p in paths)
        )
        calls = [call.args for call in self.client.get.call_args_list]
        base = "https://api.telegram.org/bot" + self.token
        self.assertEqual(calls[0], (base + "/getStickerSet", {"name": "First"}))
        self.assertEqual(
            calls[2::2], [(base + "/getFile", {"file_id": x["file_id"]}) for x in items]
        )
        self.assertEqual(
            calls[3::2],
            [
                (
                    f"https://api.telegram.org/file/bot{self.token}/stickers/file_2.bin",
                    None,
                )
            ]
            * 3,
        )
        self.assertTrue(all(reply.closed for reply in replies))
        self.client.close.assert_not_called()

    def test_refuse_redirect_and_invalid_paths(self):
        for path in ("//evil/abc", "../a", "x/%2e%2e/b", "https://evil", "a?b", "a\\b"):
            self.client.get.return_value = ok(file_path=path)
            with self.assertRaisesRegex(bot.BotError, "invalid_file_path"):
                self.bot.download({"file_id": "x"})
        self.client.get.side_effect = [
            ok(file_path="a"),
            Response(status=302, location="https://evil"),
        ]
        with self.assertRaisesRegex(bot.BotError, "redirect_refused"):
            self.bot.download({"file_id": "x"})
        self.assertEqual(self.client.get.call_count, 8)

    def test_bad_metadata_and_stream_limit(self):
        with patch.object(bot, "_MAX_FILE", 3):
            with self.assertRaisesRegex(bot.BotError, "too_large"):
                self.bot.download({"file_id": "x", "file_size": 4})
            self.client.get.assert_not_called()
            for response in (
                Response(b"ab", b"cd"),
                Response(b"a", **{"content-length": "4"}),
                Response(b"a", **{"content-length": "2"}),
                Response(b""),
                Response(b"ab"),
            ):
                self.client.get.side_effect = [ok(file_path="a", file_size=3), response]
                with self.assertRaisesRegex(bot.BotError, "too_large|invalid_size"):
                    self.bot.download({"file_id": "x"})
                self.assertTrue(response.closed)
                self.assertFalse(list(self.root.iterdir()))

    def test_retries_and_redaction(self):
        secret = self.token + " http://user:password@proxy"
        self.client.get.side_effect = [
            TimeoutError(secret),
            Response(status=503),
            OSError(secret),
            TimeoutError(secret),
        ]
        try:
            self.bot.get_sticker_set("A")
        except bot.BotError as error:
            self.assertEqual(error.code, "network_error")
            self.assertNotIn(self.token, traceback.format_exc())
            self.assertNotIn("password", traceback.format_exc())
        else:
            self.fail("网络异常未上报")
        self.assertEqual(self.client.get.call_count, 4)
        self.assertAlmostEqual(self.now, 7)

    def test_rate_limit_and_interrupted_download(self):
        self.client.get.side_effect = [
            Response(b'{"parameters":{"retry_after":2}}', status=429),
            ok(file_path="a"),
            Response(b"partial", OSError(self.token)),
            Response(b"busy", status=429, **{"retry-after": "3"}),
            Response(b"whole"),
        ]
        path = self.root / self.bot.download({"file_id": "x"})
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b"whole")
        self.assertAlmostEqual(self.now, 6)

    def test_cancel_wait_and_partial_download(self):
        self.client.get.return_value = Response(
            b'{"parameters":{"retry_after":100}}', status=429
        )
        self.context.check_cancelled.side_effect = lambda: self.cancel_if(self.now > 0)
        with self.assertRaises(TaskCancelled):
            self.bot.get_sticker_set("A")
        self.assertEqual(self.now, 0.1)
        self.client.get.assert_called_once()
        self.now = 101
        self.context.check_cancelled.side_effect = lambda: self.cancel_if(
            any(self.root.iterdir())
        )
        self.client.get.side_effect = [ok(file_path="a"), Response(b"a", b"b")]
        with self.assertRaises(TaskCancelled):
            self.bot.download({"file_id": "x"})
        self.assertFalse(list(self.root.iterdir()))

    def test_mixed_rate_and_network_retries_use_separate_budgets(self):
        self.client.get.side_effect = [
            TimeoutError(),
            Response(status=429, **{"retry-after": "2"}),
            Response(status=503),
            Response(status=429, **{"retry-after": "3"}),
            OSError(),
            Response(status=429, **{"retry-after": "4"}),
            ok(stickers=[]),
        ]
        self.assertEqual(self.bot.get_sticker_set("A")["stickers"], [])
        self.assertEqual(self.client.get.call_count, 7)
        self.assertAlmostEqual(self.now, 16)

    def test_rate_limit_exhaustion_and_excessive_wait(self):
        self.client.get.side_effect = [
            Response(status=429, **{"retry-after": "1"}) for _ in range(4)
        ]
        with self.assertRaisesRegex(bot.BotError, "rate_limited"):
            self.bot.get_sticker_set("A")
        self.assertEqual(self.client.get.call_count, 4)
        self.assertAlmostEqual(self.now, 3)
        self.client.get.side_effect = [Response(status=429, **{"retry-after": "9999"})]
        for name in ("B", "C"):
            with self.assertRaisesRegex(bot.BotError, "rate_limited"):
                self.bot.get_sticker_set(name)
        self.assertEqual(self.client.get.call_count, 5)
        self.assertAlmostEqual(self.now, 4)

    # 复用 SDK 取消异常。
    def cancel_if(self, condition):
        if condition:
            raise TaskCancelled()

    def test_permanent_errors(self):
        for reply, code in (
            (Response(b"bad", status=401), "unauthorized"),
            (Response(b"bad"), "invalid_response"),
            (ok(sticker_type="custom_emoji"), "unsupported_set"),
            (Response(b'{"ok":false,"description":"secret-token"}'), "request_failed"),
        ):
            self.client.get.reset_mock()
            self.client.get.return_value = reply
            with self.assertRaises(bot.BotError) as caught:
                self.bot.get_sticker_set("A")
            self.assertEqual(str(caught.exception), code)
            self.client.get.assert_called_once()

    def test_http_transport_proxy_and_close(self):
        for scheme in ("http", "https", "socks5", "socks5h"):
            proxy = f"{scheme}://user:secret@localhost:8080"
            httpx = Mock()
            transport = httpx.HTTPTransport.return_value
            transport.handle_request.return_value = ok(stickers=[])
            with patch.dict(sys.modules, httpx=httpx):
                with bot.BotClient(self.token, self.context, proxy=proxy) as api:
                    api.get_sticker_set("A")
            httpx.HTTPTransport.assert_called_once_with(proxy=proxy, trust_env=False)
            transport.close.assert_called_once()
        with self.assertRaisesRegex(bot.BotError, "invalid_proxy"):
            bot.BotClient(self.token, self.context, proxy="ftp://secret@proxy")

    def test_preview_isolates_errors_and_omits_ids(self):
        self.client.get.side_effect = [
            ok(title="猫", stickers=[{"file_id": "private", "is_video": True}]),
            Response(status=400),
            ok(stickers=[{"is_animated": True}, {"is_animated": True}, {}]),
        ]
        result = self.bot.preview("Cats\nt.me/addstickers/cats\n?\nMissing\nDogs")
        self.assertEqual(
            result,
            {
                "packs": [
                    dict(name="Cats", title="猫", count=1, animated=0, video=1),
                    dict(name="Dogs", title="Dogs", count=3, animated=2, video=0),
                ],
                "invalid_lines": [3],
                "errors": [{"name": "Missing", "code": "request_failed"}],
            },
        )
        self.client.get.side_effect = TaskCancelled()
        with self.assertRaises(TaskCancelled):
            self.bot.preview("Cats\nDogs")

    def test_download_window_and_order(self):
        first_four = Barrier(4, timeout=3)
        last_ready = Event()
        pulled = []

        # 队头等第四项完成后再返回，第二项单独失败。
        def download(item):
            if item < 4:
                first_four.wait()
            if item == 3:
                last_ready.set()
            if item == 0:
                self.assertTrue(last_ready.wait(3))
            if item == 1:
                raise bot.BotError("invalid_size")
            return str(item)

        # 完成但未交付的条目也占用窗口。
        def source():
            for item in range(8):
                pulled.append(item)
                yield item

        with patch.object(self.bot, "download", download):
            with closing(self.bot.download_ordered(source())) as results:
                self.assertEqual(next(results), (0, "0", ""))
                self.assertEqual(pulled, list(range(4)))
                self.assertEqual(next(results), (1, "", "invalid_size"))
                self.assertEqual(pulled, list(range(5)))
                self.assertEqual(list(results), [(i, str(i), "") for i in range(2, 8)])

    def test_close_drains_workers_and_keeps_only_delivered_files(self):
        ready = Barrier(4, timeout=3)
        threads = []

        # 所有下载均已创建文件，关闭时必须等线程退出后回收其余结果。
        def download(item):
            threads.append(current_thread())
            (self.root / str(item)).touch()
            ready.wait()
            return str(item)

        with patch.object(self.bot, "download", download):
            with closing(self.bot.download_ordered(range(10))) as results:
                self.assertEqual(next(results), (0, "0", ""))
        self.assertEqual(list(self.root.iterdir()), [self.root / "0"])
        self.assertTrue(all(not t.is_alive() for t in threads))

    def test_worker_exception_cleans_undelivered_files(self):
        for failure in (TaskCancelled, RuntimeError):
            ready = Barrier(4, timeout=3)

            # 队头异常时其余三个文件均未交付。
            def download(item):
                if item:
                    (self.root / str(item)).touch()
                ready.wait()
                if not item:
                    raise failure()
                return str(item)

            with patch.object(self.bot, "download", download):
                with self.assertRaises(failure):
                    list(self.bot.download_ordered(range(4)))
            self.assertFalse(list(self.root.iterdir()))

    def test_concurrent_short_backoff_cannot_override_rate_limit(self):
        started = Barrier(2, timeout=3)
        limited = Event()
        retry = Event()
        deferred = self.bot._defer
        seen = set()

        # 让 503 的短退避发生在 429 已经登记之后。
        def defer(seconds):
            if seconds == 1:
                self.assertTrue(limited.wait(3))
                deferred(seconds)
                retry.set()
            else:
                deferred(seconds)
                limited.set()
                self.assertTrue(retry.wait(3))

        # 两个首请求并发，重试不得提前。
        def get(url, params):
            if params is None:
                return Response(b"ok")
            key = params["file_id"]
            if key in seen:
                self.assertGreaterEqual(self.now, 9)
                return ok(file_path="a")
            seen.add(key)
            started.wait()
            if key == "a":
                return Response(status=429, **{"retry-after": "9"})
            return Response(status=503)

        self.client.get.side_effect = get
        with patch.object(self.bot, "_defer", defer):
            results = list(self.bot.download_ordered([{"file_id": x} for x in "ab"]))
        self.assertEqual([code for _, _, code in results], ["", ""])
        self.assertEqual(self.client.get.call_count, 6)

    def test_real_httpx_transport_offline(self):
        try:
            import httpx
        except ModuleNotFoundError as error:
            if error.name == "httpx":
                self.skipTest("当前环境未安装 httpx")
            raise
        import httpcore

        # 仅替换网络连接池，使用实际 Request、HTTPTransport 和原始响应流。
        with patch.object(httpcore.ConnectionPool, "handle_request") as send:
            send.return_value = httpcore.Response(
                200, content=b'{"ok":true,"result":{"stickers":[]}}'
            )
            with bot.BotClient(self.token, self.context) as api:
                self.assertIsInstance(api._client.transport, httpx.HTTPTransport)
                self.assertEqual(api.preview("Cats")["packs"][0]["count"], 0)
            send.assert_called_once()
            request = send.call_args.args[0]
            self.assertEqual(request.url.host, b"api.telegram.org")
            self.assertEqual(request.extensions["timeout"]["read"], 15)
