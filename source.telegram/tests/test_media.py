import gzip
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT.parents[1] / "packages/plugin-sdk/src"))

from ohmymeme_plugin_sdk import TaskCancelled  # noqa: E402
from ohmymeme_plugin_telegram import media  # noqa: E402

WEBM = b"\x1a\x45\xdf\xa3test"
PAM = b"P7\nWIDTH 2\nHEIGHT 1\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n"


def tgs(**values):
    # 使用两帧的透明动画作为默认输入。
    doc = dict(v="5.5", w=8, h=4, fr=20, ip=0, op=2, layers=[{"ty": 4}])
    return gzip.compress(json.dumps({**doc, **values}).encode())


def render(frame_num, width, height):
    # 轮换透明像素的位置，验证 GIF 的背景恢复。
    frame = Image.new("RGBA", (width, height))
    frame.putpixel((frame_num % 2, 0), (255, 0, 0, 255))
    return frame


class MediaTests(unittest.TestCase):
    def setUp(self):
        # 每个用例独占临时目录和假工具。
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "fake tool.exe"
        self.path.touch()
        self.animation = MagicMock()
        self.animation.__enter__.return_value = self.animation
        self.animation.lottie_animation_get_totalframe.return_value = 2
        self.animation.render_pillow_frame.side_effect = render
        self.factory = self.enterContext(
            patch.object(media, "_animation", return_value=self.animation)
        )
        self.spawn = self.enterContext(patch.object(media.subprocess, "Popen"))
        self.proc = self.spawn.return_value
        self.proc.communicate.return_value = (b" V..... libvpx-vp9 VP9\n", None)
        self.proc.returncode = self.proc.poll.return_value = 0

    def convert(self, data, **kwargs):
        return media.convert_media(data, workspace=self.root, **kwargs)

    def test_original_bytes(self):
        for fmt, ext in media.ORIGINALS.items():
            with self.subTest(fmt=fmt), io.BytesIO() as buf:
                options = {}
                if fmt in ("WEBP", "GIF"):
                    options = dict(
                        save_all=True, append_images=[render(1, 8, 4)], duration=50
                    )
                render(0, 8, 4).convert("RGB").save(buf, fmt, **options)
                data = buf.getvalue()
                self.assertEqual(self.convert(data, output_format="gif"), (ext, data))
        self.spawn.assert_not_called()

    def test_bad_images_and_options(self):
        for data, code in [
            (b"none", "unsupported_media"),
            (b"GIF89a", "invalid_image"),
        ]:
            with self.assertRaisesRegex(media.MediaError, code):
                self.convert(data)
        with self.assertRaisesRegex(media.MediaError, "invalid_media_options"):
            self.convert(tgs(), quality="invalid")
        with patch.object(media, "MAX_BYTES", 2), self.assertRaisesRegex(
            media.MediaError, "media_limit"
        ):
            self.convert(WEBM)

    def test_tgs_rejects_invalid_streams_resources_and_excess_before_render(self):
        for data in (
            tgs()[:-1],
            tgs() + tgs(),
            gzip.compress(b"{}"),
            gzip.compress(b"not json"),
            tgs(assets=[{"p": "external.png"}]),
            tgs(fr=float("nan")),
            tgs(layers=[]),
            tgs(h=0),
            tgs(fr=0),
            tgs(op=300),
            tgs(w=2560, h=2560, op=20),
            gzip.compress(b" " * (media.MAX_JSON + 1)),
        ):
            with self.subTest(length=len(data)), self.assertRaises(media.MediaError):
                self.convert(data, quality="high")
        self.factory.assert_not_called()

    def test_tgs_transparency_timing_and_loop(self):
        for fmt in ("webp", "gif"):
            with self.subTest(fmt=fmt):
                ext, data = self.convert(tgs(), output_format=fmt)
                self.assertEqual(ext, "." + fmt)
                with Image.open(io.BytesIO(data)) as image:
                    self.assertEqual(image.size, (8, 4))
                    self.assertEqual(image.n_frames, 2)
                    self.assertEqual(image.info["loop"], 0)
                    for i in range(2):
                        image.seek(i)
                        pixels = image.convert("RGBA")
                        self.assertEqual(pixels.getpixel((i, 0))[3], 255)
                        self.assertEqual(pixels.getpixel((1 - i, 0))[3], 0)
                        self.assertEqual(image.info["duration"], 50)
        self.assertEqual(self.animation.__exit__.call_count, 2)

    def test_presets_sample_original_frames(self):
        self.animation.lottie_animation_get_totalframe.return_value = 60
        for quality, edge, rate, q in [
            ("small", 256, 20, 70),
            ("standard", 512, 30, 85),
            ("high", 640, 60, 95),
        ]:
            with patch.object(media, "_encode", return_value=b"ok") as encode:
                self.animation.reset_mock()
                self.convert(tgs(w=640, h=32, op=60, fr=60), quality=quality)
                calls = self.animation.render_pillow_frame.call_args_list
                self.assertEqual(len(calls), rate)
                self.assertEqual(
                    calls[-1].kwargs,
                    dict(
                        frame_num=60 - 60 // rate, width=edge, height=round(edge / 20)
                    ),
                )
                self.assertEqual(encode.call_args.args[1:4], (1, "webp", q))

    def test_premultiplied_edges_keep_color(self):
        frame = Image.new("RGBA", (8, 4), (128, 0, 0, 128))
        self.animation.render_pillow_frame.side_effect = [frame]
        _, data = self.convert(tgs(op=1))
        with Image.open(io.BytesIO(data)) as image:
            red, _, _, alpha = image.convert("RGBA").getpixel((0, 0))
            self.assertGreater(red, 245)
            self.assertEqual(alpha, 128)

    def test_probe_deadline(self):
        self.proc.poll.return_value = None
        with patch.object(media.time, "monotonic", side_effect=[0, 0, 2]):
            with self.assertRaisesRegex(media.MediaError, "media_timeout"):
                media.check_ffmpeg(self.path, timeout=1)
        self.proc.kill.assert_called_once()
        self.proc.wait.assert_called_once()

    def test_cancel_during_render_closes_animation(self):
        def cancel():
            if self.animation.render_pillow_frame.called:
                raise TaskCancelled()

        with self.assertRaises(TaskCancelled):
            self.convert(tgs(), check_cancelled=cancel)
        self.animation.__exit__.assert_called_once()

    def test_probe_requires_explicit_decoder(self):
        for path in (None, "ffmpeg", self.root, self.root / "missing"):
            with self.assertRaisesRegex(media.MediaError, "no_ffmpeg"):
                media.check_ffmpeg(path)
        self.spawn.assert_not_called()
        self.assertTrue(media.check_ffmpeg(self.path))
        self.assertEqual(self.spawn.call_args.args[0][0], str(self.path))
        self.proc.communicate.return_value = (b" V..... vp9", None)
        with self.assertRaisesRegex(media.MediaError, "ffmpeg_unsupported"):
            media.check_ffmpeg(self.path)

    def test_webm_alpha_decoder_and_cleanup(self):
        def decode(cmd, **kwargs):
            self.assertLess(cmd.index("libvpx-vp9"), cmd.index("-i"))
            self.assertIn("format=rgba", cmd[cmd.index("-vf") + 1])
            self.assertEqual(Path(cmd[cmd.index("-i") + 1]).read_bytes(), WEBM)
            color, empty = b"\xff\0\0\xff", bytes(4)
            Path(cmd[-1]).write_bytes(PAM + color + empty + PAM + empty + color)
            return self.proc

        self.spawn.side_effect = decode
        for fmt in ("gif", "webp"):
            _, data = self.convert(WEBM, ffmpeg_path=self.path, output_format=fmt)
            with Image.open(io.BytesIO(data)) as image:
                self.assertEqual(image.n_frames, 2)
                image.seek(1)
                self.assertEqual(image.convert("RGBA").getpixel((0, 0))[3], 0)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_webm_failure_is_local(self):
        with self.assertRaisesRegex(media.MediaError, "no_ffmpeg"):
            self.convert(WEBM)
        self.proc.returncode = 1
        with self.assertRaisesRegex(media.MediaError, "webm_decode_failed"):
            self.convert(WEBM, ffmpeg_path=self.path)
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertEqual(self.convert(tgs())[0], ".webp")

    def test_cancel_and_timeout_kill_then_wait(self):
        self.proc.poll.return_value = None
        self.proc.communicate.side_effect = subprocess.TimeoutExpired("ffmpeg", 0.1)
        for error in (TaskCancelled(), media.MediaError("media_timeout")):
            self.proc.reset_mock()
            cancel = Mock(side_effect=[None, None, None, error])
            with self.assertRaises(type(error)):
                self.convert(WEBM, ffmpeg_path=self.path, check_cancelled=cancel)
            self.proc.kill.assert_called_once()
            self.proc.wait.assert_called_once()
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_locked_webm_cleanup_preserves_cancellation(self):
        # 模拟 Windows 临时目录仍被占用，取消异常必须原样返回。
        self.proc.poll.return_value = None
        self.proc.communicate.side_effect = subprocess.TimeoutExpired("ffmpeg", 0.1)
        cancel = Mock(side_effect=[None, None, None, TaskCancelled()])

        def locked(folder, *, ignore_errors=False):
            if not ignore_errors:
                raise PermissionError(folder)

        with patch.object(media.shutil, "rmtree", side_effect=locked) as cleanup:
            with self.assertRaises(TaskCancelled):
                self.convert(WEBM, ffmpeg_path=self.path, check_cancelled=cancel)
            cleanup.assert_called_once()

    def test_undrained_keeps_handle_and_files(self):
        self.proc.poll.return_value = None
        self.proc.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 5)
        with patch.object(media.time, "monotonic", side_effect=[0, 0, 0, 2]):
            with self.assertRaisesRegex(
                media.MediaError, "process_not_drained"
            ) as raised:
                self.convert(WEBM, ffmpeg_path=self.path, timeout=1)
        self.assertIs(raised.exception.process, self.proc)
        self.assertTrue((raised.exception.workspace / "in.webm").is_file())
