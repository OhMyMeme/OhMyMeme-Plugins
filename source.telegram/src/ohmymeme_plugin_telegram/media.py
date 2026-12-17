import io
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path

from ohmymeme_plugin_sdk import TaskCancelled

MAX_BYTES = 20 * 1024 * 1024
MAX_EDGE = 2560
MAX_JSON = 2 * 1024 * 1024
MAX_SECONDS = 10
MAX_PIXELS = 512 * 512 * 180
PRESETS = {"small": (256, 20, 70), "standard": (512, 30, 85), "high": (2560, 60, 95)}
ORIGINALS = {"WEBP": ".webp", "PNG": ".png", "JPEG": ".jpg", "GIF": ".gif"}


class MediaError(RuntimeError):
    # 只向调用方暴露稳定的单张错误码。
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def detect_extension(data):
    """按内容识别候选格式，转换时再做完整校验。"""
    if data.startswith(b"\x1f\x8b\x08"):
        return ".tgs"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return ""


def _check_size(width, height):
    # 在分配像素缓冲区前检查尺寸。
    if any(type(n) is not int or not 1 <= n <= MAX_EDGE for n in (width, height)):
        raise MediaError("media_limit")


def _read_tgs(data):
    # 只接收单个完整 gzip 流，限制解压体积并拒绝外部图片资源。
    try:
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(data, MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise MediaError("media_limit")
        if not decoder.eof or decoder.unused_data:
            raise MediaError("invalid_tgs")
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("v"), str):
            raise MediaError("invalid_tgs")
        if not isinstance(doc.get("layers"), list) or not doc["layers"]:
            raise MediaError("invalid_tgs")
        assets = doc.get("assets", [])
        if not isinstance(assets, list) or any(
            not isinstance(asset, dict)
            or "p" in asset
            or "u" in asset
            or not isinstance(asset.get("layers"), list)
            for asset in assets
        ):
            raise MediaError("invalid_tgs")
        _check_size(doc["w"], doc["h"])
        start, end, fps = doc["ip"], doc["op"], doc["fr"]
        if any(type(n) not in (int, float) for n in (start, end, fps)):
            raise MediaError("invalid_tgs")
        if not (0 <= start < end <= 100000 and 1 <= fps <= 60):
            raise MediaError("media_limit")
        seconds = (end - start) / fps
        if end - start < 1 or seconds > MAX_SECONDS:
            raise MediaError("media_limit")
        return json.dumps(doc, allow_nan=False), doc, seconds
    except (zlib.error, KeyError, ValueError, RecursionError):
        raise MediaError("invalid_tgs") from None


def _animation(text):
    # 包装库导入时会查找动态库，先确认 wheel 自带原生实现。
    spec = find_spec("rlottie_python")
    name = {"win32": "rlottie.dll", "darwin": "librlottie.dylib"}.get(
        sys.platform, "librlottie.so"
    )
    if not spec or not spec.origin or not Path(spec.origin).with_name(name).is_file():
        raise MediaError("no_rlottie")
    try:
        from rlottie_python import LottieAnimation

        return LottieAnimation.from_data(data=text)
    except (ImportError, OSError):
        raise MediaError("no_rlottie") from None


def _render(data, preset, check, stack):
    # 以原帧序号等距采样，时长独立于降帧和取整。
    from PIL import Image

    text, doc, seconds = _read_tgs(data)
    edge, rate, _ = preset
    scale = min(1, edge / max(doc["w"], doc["h"]))
    width, height = (max(1, round(doc[k] * scale)) for k in ("w", "h"))
    count = max(1, math.floor(seconds * min(rate, doc["fr"]) + 1e-8))
    if width * height * count > MAX_PIXELS:
        raise MediaError("media_limit")
    frames = []
    check()
    with _animation(text) as animation:
        if not animation.animation_p:
            raise MediaError("invalid_tgs")
        total = animation.lottie_animation_get_totalframe()
        if not 1 <= total <= MAX_SECONDS * 60:
            raise MediaError("invalid_tgs")
        for i in range(count):
            check()
            # rlottie 使用预乘 BGRA，包装库仅交换通道，需还原半透明像素。
            with animation.render_pillow_frame(
                frame_num=i * total // count, width=width, height=height
            ) as rendered:
                with Image.frombytes("RGBa", rendered.size, rendered.tobytes()) as raw:
                    frame = raw.convert("RGBA")
            stack.callback(frame.close)
            frames.append(frame)
    return frames, seconds


def _run(path, args, check, capture=False):
    # 检测和转换共用取消与回收路径。未退出时把句柄留给任务所有者。
    if not path or not Path(path).is_absolute() or not Path(path).is_file():
        raise MediaError("no_ffmpeg")
    check()
    try:
        proc = subprocess.Popen(
            [str(path), "-nostdin", "-hide_banner", "-loglevel", "error", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise MediaError("no_ffmpeg") from None
    try:
        while True:
            check()
            try:
                output, _ = proc.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
        check()
        if proc.returncode:
            raise MediaError("ffmpeg_unsupported" if capture else "webm_decode_failed")
        return output
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                error = MediaError("process_not_drained")
                error.process = proc
                raise error from None
        if proc.stdout:
            proc.stdout.close()


def _checker(check_cancelled, timeout):
    # SDK 取消异常原样向上传递。
    end = time.monotonic() + timeout

    def check():
        if check_cancelled:
            check_cancelled()
        if time.monotonic() >= end:
            raise MediaError("media_timeout")

    return check


def check_ffmpeg(path, *, check_cancelled=None, timeout=5):
    """检测已授权工具的 VP9 透明解码能力，失败抛出 MediaError。"""
    check = _checker(check_cancelled, timeout)
    output = _run(path, ["-decoders"], check, capture=True)
    if not re.search(rb"(?m)^\s*V\S*\s+libvpx-vp9\s", output):
        raise MediaError("ffmpeg_unsupported")
    return True


def _read_frames(stream, rate, check, stack):
    # PAM 带尺寸头，逐帧检查累计像素、时长和文件完整性。
    from PIL import Image

    frames = []
    pixels = 0
    while magic := stream.readline(8):
        check()
        header = b"".join(stream.readline(64) for _ in range(6))
        match = re.fullmatch(
            rb"WIDTH (\d+)\nHEIGHT (\d+)\nDEPTH 4\nMAXVAL 255\n"
            rb"TUPLTYPE RGB_ALPHA\nENDHDR\n",
            header,
        )
        if magic != b"P7\n" or not match:
            raise MediaError("webm_decode_failed")
        size = tuple(map(int, match.groups()))
        _check_size(*size)
        pixels += math.prod(size)
        if pixels > MAX_PIXELS or len(frames) >= rate * MAX_SECONDS:
            raise MediaError("media_limit")
        raw = stream.read(math.prod(size) * 4)
        if len(raw) != math.prod(size) * 4 or (frames and frames[0].size != size):
            raise MediaError("webm_decode_failed")
        frame = Image.frombytes("RGBA", size, raw)
        stack.callback(frame.close)
        frames.append(frame)
    if not frames:
        raise MediaError("webm_decode_failed")
    return frames, len(frames) / rate


def _decode_webm(data, workspace, path, preset, check, stack):
    # 解码一帧额外数据以区分超限与完整输出，不静默截断。
    edge, rate, _ = preset
    folder = Path(tempfile.mkdtemp(dir=workspace)).resolve()
    source, output = folder / "in.webm", folder / "frames.pam"
    try:
        source.write_bytes(data)
        filters = (
            f"fps={rate},scale='min(iw,{edge})':'min(ih,{edge})':"
            "force_original_aspect_ratio=decrease,format=rgba"
        )
        args = [
            "-xerror",
            "-protocol_whitelist",
            "file",
            "-f",
            "matroska",
            "-threads",
            "1",
            "-max_pixels",
            str(MAX_EDGE**2),
            "-c:v",
            "libvpx-vp9",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            filters,
            "-frames:v",
            str(rate * MAX_SECONDS + 1),
            "-fs",
            str(MAX_PIXELS * 4 + 65536),
            "-threads",
            "1",
            "-c:v",
            "pam",
            "-f",
            "image2pipe",
            str(output),
        ]
        _run(path, args, check)
        if not output.is_file():
            raise MediaError("webm_decode_failed")
        with output.open("rb") as stream:
            return _read_frames(stream, rate, check, stack)
    except MediaError as exc:
        if exc.code == "process_not_drained":
            exc.workspace = folder
            folder = None
        raise
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=sys.exception() is not None)


def _encode(frames, seconds, fmt, quality, check):
    # GIF 以百分之一秒计时，按累计时间取整防止多帧漂移。
    unit = 10 if fmt == "gif" else 1
    ticks = [
        round(i * seconds * 1000 / unit / len(frames)) for i in range(len(frames) + 1)
    ]
    delays = [(b - a) * unit for a, b in zip(ticks, ticks[1:])]
    options = {"quality": quality} if fmt == "webp" else {"disposal": 2}
    check()
    with io.BytesIO() as output:
        frames[0].save(
            output,
            format=fmt.upper(),
            save_all=True,
            append_images=frames[1:],
            duration=delays if len(frames) > 1 else delays[0],
            loop=0,
            **options,
        )
        check()
        if output.tell() > MAX_BYTES:
            raise MediaError("media_limit")
        return output.getvalue()


def convert_media(
    data,
    *,
    workspace,
    ffmpeg_path=None,
    output_format="webp",
    quality="standard",
    check_cancelled=None,
    timeout=120,
):
    """接收缓存或下载字节，返回 (含点扩展名, 图片字节)。"""
    check = _checker(check_cancelled, timeout)
    check()
    if len(data) > MAX_BYTES:
        raise MediaError("media_limit")
    ext = detect_extension(data)
    if not ext:
        raise MediaError("unsupported_media")
    if quality not in PRESETS or output_format not in ("webp", "gif"):
        raise MediaError("invalid_media_options")
    preset = PRESETS[quality]
    try:
        from PIL import Image
    except ImportError:
        raise MediaError("no_pillow") from None
    failure = "invalid_image"
    try:
        if ext in ORIGINALS.values():
            with Image.open(io.BytesIO(data), formats=list(ORIGINALS)) as image:
                _check_size(*image.size)
                if ORIGINALS.get(image.format) != ext:
                    raise MediaError(failure)
                image.load()
            check()
            return ext, data
        with ExitStack() as stack:
            if ext == ".tgs":
                failure = "tgs_render_failed"
                frames, seconds = _render(data, preset, check, stack)
            else:
                failure = "webm_decode_failed"
                frames, seconds = _decode_webm(
                    data, workspace, ffmpeg_path, preset, check, stack
                )
            failure = "media_encode_failed"
            result = _encode(frames, seconds, output_format, preset[2], check)
            return "." + output_format, result
    except (TaskCancelled, MediaError):
        raise
    except Exception:
        raise MediaError(failure) from None
