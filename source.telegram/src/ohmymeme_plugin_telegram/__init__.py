"""Telegram Desktop 缓存表情包提取"""

import hashlib
import logging
import os
import platform
import shutil
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from threading import RLock

from ohmymeme_plugin_sdk import TaskCancelled, logged_action
from ohmymeme_plugin_sdk.rpc import RpcError

from . import account, media, online
from .media import detect_extension

logger = logging.getLogger(__name__)

_MEDIA_ERRORS = {
    "no_ffmpeg": "请为 WebM 贴纸选择可执行的 FFmpeg 文件",
    "ffmpeg_unsupported": "所选 FFmpeg 缺少 libvpx-vp9 解码器",
    "webm_disabled": "WebM 转换已关闭",
    "no_rlottie": "TGS 渲染需要插件包中的 rlottie-python",
    "no_pillow": "图片处理需要插件包中的 Pillow",
    "invalid_tgs": "TGS 文件损坏或包含不支持的资源",
    "invalid_image": "图片文件损坏",
    "unsupported_media": "无法识别媒体格式",
    "media_limit": "媒体超过大小、尺寸或动画处理上限",
    "media_timeout": "媒体处理超时",
    "invalid_media_options": "动图格式或质量设置无效",
    "webm_decode_failed": "WebM 解码失败",
    "tgs_render_failed": "TGS 渲染失败",
    "media_encode_failed": "动图编码失败",
    "media_io_error": "无法读取或写入临时图片",
}

_TG_STATE = {
    "status": "idle",
    "progress": 0,
    "message": "",
    "error": "",
    "error_code": "",
    "total": 0,
    "done": 0,
    "imported": 0,
    "linked": 0,
    "already_member": 0,
    "rejected": 0,
    "convert_failed": 0,
    "skipped_static": 0,
    "elapsed_s": 0,
}


class TelegramError(RuntimeError):
    # 稳定插件错误码与中文说明，不携带操作密码或宿主异常原文。
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _import_tgcrypto():
    """惰性导入 tgcrypto，缺失返回 None"""
    try:
        import tgcrypto

        return tgcrypto
    except ImportError:
        return None


def _import_crypto():
    """惰性导入 cryptography，缺失返回 None"""
    try:
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        return default_backend, Cipher, algorithms, modes
    except ImportError:
        return None


def is_valid_tdata(path):
    """检查授权目录中的常规密钥文件标记。"""
    return _local_key_path(path) is not None


def _is_link(path):
    # 拒绝通过符号链接或 junction 进入其他目录。
    path = Path(path)
    return path.is_symlink() or path.is_junction()


def _local_key_path(path):
    # 只检查文件类型，不读取用于解密的内容。
    if not path or _is_link(path) or not os.path.isdir(path):
        return None
    for name in ("key_datas", "key_data"):
        candidate = Path(path) / name
        if not _is_link(candidate) and candidate.is_file():
            return str(candidate)
    return None


def tdata_candidates():
    # 根据平台生成提示，不访问未授权位置。
    sys_name = platform.system()
    if sys_name == "Windows":
        appdata = os.environ.get("APPDATA", "")
        return [os.path.join(appdata or "%APPDATA%", "Telegram Desktop", "tdata")]
    if sys_name == "Darwin":
        return ["~/Library/Application Support/Telegram Desktop/tdata"]
    return [
        "~/.local/share/TelegramDesktop/tdata",
        "~/.TelegramDesktop/tdata",
        "~/snap/telegram-desktop/current/.local/share/TelegramDesktop/tdata",
        "~/.var/app/org.telegram.desktop/data/TelegramDesktop/tdata",
    ]


def _sha1(data):
    return hashlib.sha1(data).digest()


def _sha256(data):
    return hashlib.sha256(data).digest()


def _prepare_aes_oldmtp(key, msg_key):
    sha1_a = _sha1(msg_key[:16] + key[8:40])
    sha1_b = _sha1(key[40:56] + msg_key[:16] + key[56:72])
    sha1_c = _sha1(key[72:104] + msg_key[:16])
    sha1_d = _sha1(msg_key[:16] + key[104:136])
    aes_key = sha1_a[:8] + sha1_b[8:20] + sha1_c[4:16]
    aes_iv = sha1_a[8:20] + sha1_b[:8] + sha1_c[16:20] + sha1_d[:8]
    return aes_key, aes_iv


def _aes_decrypt_local(src, key, key128):
    tgcrypto = _import_tgcrypto()
    if tgcrypto is None:
        raise TelegramError("no_tgcrypto", "插件缺少 tgcrypto 依赖，请使用完整插件包")
    aes_key, aes_iv = _prepare_aes_oldmtp(key, key128)
    return bytearray(tgcrypto.ige256_decrypt(src, aes_key, aes_iv))


def _decrypt_local(encrypted, key):
    encrypted_key = encrypted[:16]
    decrypted = _aes_decrypt_local(encrypted[16:], key, encrypted_key)
    if _sha1(decrypted)[:16] != encrypted_key:
        raise ValueError("bad checksum for decrypted data")
    data_len = struct.unpack_from("<I", decrypted)[0]
    return decrypted[4:data_len]


def _create_local_key(passcode, salt):
    h = hashlib.sha512(salt + passcode + salt).digest()
    iter_count = 100000 if passcode else 1
    return bytearray(hashlib.pbkdf2_hmac("sha512", h, salt, iter_count, 256))


def _read_tdf_file(path):
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic != b"TDF$":
            raise ValueError(f"not a TDF$ file: {magic!r}")
        version = f.read(4)
        data = f.read()
    payload = data[:-16]
    stored_md5 = data[-16:]
    m = hashlib.md5()
    m.update(payload)
    m.update(len(payload).to_bytes(4, "little"))
    m.update(version)
    m.update(b"TDF$")
    if m.digest() != stored_md5:
        raise ValueError(f"MD5 checksum mismatch in {path}")
    return payload


def read_local_key(key_path, passcode=""):
    """从 key_datas 读取本地加密密钥"""
    raw = _read_tdf_file(key_path)
    stream = memoryview(raw)
    pos = 0

    def read_qbytearray():
        nonlocal pos
        size = struct.unpack_from(">I", stream, pos)[0]
        pos += 4
        chunk = bytes(stream[pos : pos + size])
        pos += size
        return chunk

    salt = read_qbytearray()
    key_encrypted = read_qbytearray()
    _info_encrypted = read_qbytearray()
    pass_key = _create_local_key(passcode.encode(), salt)
    key_data = _decrypt_local(key_encrypted, pass_key)
    return bytearray(key_data)


class _CTRDecryptor:
    def __init__(self, key, iv):
        self.key = key
        self.iv = bytearray(iv)
        self.block_index = 0

    def decrypt(self, src):
        crypto = _import_crypto()
        if crypto is None:
            raise TelegramError(
                "no_cryptography", "插件缺少 cryptography 依赖，请使用完整插件包"
            )
        default_backend, Cipher, algorithms, modes = crypto
        counter = int.from_bytes(self.iv, "big") + self.block_index
        iv = counter.to_bytes(16, "big")
        cipher = Cipher(
            algorithms.AES(self.key),
            modes.CTR(iv),
            backend=default_backend(),
        )
        result = cipher.decryptor().update(src)
        self.block_index += len(src) // 16
        return result


def decrypt_tdf_file(path, key):
    """解密 TDF$ 格式文件"""
    payload = _read_tdf_file(path)
    size = struct.unpack_from(">I", payload, 0)[0]
    encrypted = payload[4 : 4 + size]
    return bytes(_decrypt_local(encrypted, key))


def decrypt_tdef_file(path, key):
    """解密 TDEF 格式文件"""
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic != b"TDEF":
            raise ValueError(f"not a TDEF file: {magic!r}")
        salt = f.read(64)
        header_encrypted = f.read(48)
        rest = f.read()
    real_key = _sha256(bytes(key[: len(key) // 2]) + salt[:32])
    iv = _sha256(bytes(key[len(key) // 2 :]) + salt[32:])[:16]
    d = _CTRDecryptor(real_key, iv)
    header = d.decrypt(header_encrypted)
    if _sha256(bytes(key) + salt + header[:16]) != header[16:]:
        raise ValueError(f"wrong key for {path}")
    return d.decrypt(rest)


def _check_ffmpeg(path):
    # 工具只能来自用户显式配置，不探测宿主 PATH。
    return bool(path and Path(path).is_absolute() and Path(path).is_file())


def _gray_thumb(path, size=32):
    """白底合成 RGBA -> 32x32 灰度缩略图, 供内容比对"""
    from PIL import Image as PILImage

    with PILImage.open(path) as im:
        im = im.convert("RGBA").resize((size, size))
        bg = PILImage.new("RGBA", im.size, (255, 255, 255, 255))
        return PILImage.alpha_composite(bg, im).convert("L")


def _thumb_diff(a, b, size=32):
    """归一化灰度差分, 0=完全一致, 1=完全相反"""
    from PIL import ImageChops

    d = ImageChops.difference(a, b)
    hist = d.histogram()
    return sum(h * i for h, i in enumerate(hist)) / (size * size * 255.0)


def _is_animated(path):
    """判断图片是否有多帧。"""
    from PIL import Image as PILImage

    try:
        with PILImage.open(path) as im:
            return getattr(im, "n_frames", 1) > 1
    except Exception:
        return False


def dedup_static_against_animated(webp_paths, threshold=0.02, check_cancelled=None):
    """去掉与动画首帧内容一致的静态 WebP，保留其他格式和原顺序。"""
    try:
        from PIL import Image as PILImage  # noqa: F401
    except ImportError:
        return list(webp_paths), 0
    animated = []
    static = []
    for p in webp_paths:
        if check_cancelled:
            check_cancelled()
        if _is_animated(p):
            animated.append(p)
        elif p.lower().endswith(".webp"):
            static.append(p)
    if not animated or not static:
        return list(webp_paths), 0
    anim_thumbs = []
    for p in animated:
        if check_cancelled:
            check_cancelled()
        try:
            anim_thumbs.append(_gray_thumb(p))
        except Exception:
            continue
    if not anim_thumbs:
        return list(webp_paths), 0
    skipped = set()
    for p in static:
        if check_cancelled:
            check_cancelled()
        try:
            t = _gray_thumb(p)
        except Exception:
            continue
        if any(_thumb_diff(t, at) < threshold for at in anim_thumbs):
            logger.info(f"skip static version of animated sticker: {p}")
            skipped.add(p)
    return [p for p in webp_paths if p not in skipped], len(skipped)


class TelegramProvider:
    def register(self, registrar):
        # 只注册描述符声明的通用动作，不提供固定宿主 Bridge。
        registrar.action("inspect", logged_action("Telegram 检查", self.inspect))
        registrar.action("pick-path", logged_action("Telegram 选择路径", self.pick_path))
        registrar.action("pick-tool", logged_action("Telegram 选择工具", self.pick_tool))
        registrar.action(
            "save-settings", logged_action("Telegram 设置", self.save_settings)
        )
        registrar.action(
            "preview-packs", logged_action("Telegram 预览", self.preview_packs)
        )
        registrar.action(
            "import-packs", logged_action("Telegram 贴纸包导入", self.import_packs)
        )
        registrar.action(
            "account-status", logged_action("Telegram 账号状态", self.account_status)
        )
        registrar.action(
            "account-send-code", logged_action("Telegram 验证码", self.account_send_code)
        )
        registrar.action(
            "account-sign-in", logged_action("Telegram 登录", self.account_sign_in)
        )
        registrar.action(
            "account-logout", logged_action("Telegram 登出", self.account_logout)
        )
        registrar.action(
            "account-list-packs",
            logged_action("Telegram 账号贴纸包列表", self.account_list_packs),
        )
        registrar.action(
            "account-import-packs",
            logged_action("Telegram 账号贴纸包导入", self.account_import_packs),
        )
        registrar.action("import", logged_action("Telegram 本地导入", self.run_import))

    def preview_packs(self, context, arguments):
        # 预览只返回展示字段和稳定错误码，下载凭据留在任务内。
        context.log("info", "Telegram 贴纸包预览开始")
        try:
            result = {**online.preview(context, arguments["text"]), "error_code": ""}
            context.log("info", "Telegram 贴纸包预览完成")
            return result
        except online.BotError as exc:
            context.log("error", "Telegram 贴纸包预览失败：%s" % exc.code)
            return {"packs": [], "invalid_lines": [], "errors": [], "error_code": exc.code}

    def import_packs(self, context, arguments):
        # 复用统一分组导入主链，保持 Bot 模式默认客户端。
        context.log("info", "Telegram 贴纸包导入任务开始")
        return self._run_import_packs(context, arguments, use_account=False)

    def account_status(self, context, arguments):
        # 返回本地账号配置与登录阶段状态，不联网也不回传密钥。
        return account.status(context)

    def account_send_code(self, context, arguments):
        # 通过 Telethon 发起验证码请求，并加密保存待验会话。
        context.log("info", "Telegram 验证码请求开始")
        return account.send_code(context, arguments["phone"])

    def account_sign_in(self, context, arguments):
        # 提交验证码或两步验证密码，成功后仅持久化加密会话。
        context.log("info", "Telegram 登录验证开始")
        return account.sign_in(
            context,
            code=arguments.get("code", ""),
            password=arguments.get("password", ""),
        )

    def account_logout(self, context, arguments):
        # 尽力远端登出并清除受保护存储中的会话与待验状态。
        context.log("info", "Telegram 登出开始")
        return account.logout(context)

    def account_list_packs(self, context, arguments):
        # 获取已安装、归档或搜索结果中的贴纸包摘要。
        return account.list_packs(
            context,
            scope=arguments.get("scope", "all"),
            query=arguments.get("query", ""),
        )

    def account_import_packs(self, context, arguments):
        # 账号直连导入，复用与 import-packs 一致的分组令牌和失败重试流程。
        context.log("info", "Telegram 账号贴纸包导入任务开始")
        return self._run_import_packs(context, arguments, use_account=True)

    def _run_import_packs(self, context, arguments, *, use_account):
        # 重试延续宿主签发的分组身份与首轮标签选择。
        if not context.supports("library.import@1/import_grouped_batch"):
            return {"packs": [], "totals": {}, "batch": {}, "retry": {},
                    "error_code": "grouped_import_unsupported"}
        retry = arguments.get("retry")
        batch = deepcopy(arguments.get("batch"))
        if retry is None and batch is None:
            batch = {
                "name": online.batch_name(),
                "include_tags": arguments.get("include_tags", False),
                "groups": {},
            }
        elif (
            not isinstance(retry, dict) or not retry or not isinstance(batch, dict)
            or not isinstance(batch.get("groups"), dict)
            or not isinstance(batch.get("name"), str)
            or not batch["name"].strip()
            or (batch["groups"] and not batch.get("batch_token"))
            or any(not isinstance(token, str) or not token.strip() for token in (
                batch.get("batch_token", "unused"), *batch["groups"].values()
            ))
            or type(batch.get("include_tags")) is not bool
            or not set(arguments["names"]).issubset(retry)
        ):
            return {"packs": [], "totals": {}, "batch": {}, "retry": {}, "error_code": "invalid_retry"}

        def submit(name, folder, items):
            # 组内序号独立于当前传输批次，重试时保留原位置。
            return online.submit_group(context, batch, name, folder, items)

        self._context = context
        try:
            self._reset_state()
            context.log("info", "正在获取 Telegram 贴纸包并准备媒体")
            if use_account:
                with account.AccountClient.from_context(context) as client:
                    result = online.import_packs(
                        context, arguments["names"], include_tags=batch["include_tags"],
                        submit=submit, retry=retry, client=client,
                    )
            else:
                result = online.import_packs(
                    context, arguments["names"], include_tags=batch["include_tags"],
                    submit=submit, retry=retry,
                )
            allocated = [pack["folder"] for pack in result["packs"] if pack["folder"]]
            for name, entry in (retry or {}).items():
                if name not in arguments["names"]:
                    reserved = dict.fromkeys([*entry.get("allocated", []), *allocated])
                    result["retry"][name] = {**entry, "allocated": list(reserved)}
            context.log("info", "Telegram 贴纸包导入完成")
            return {**result, "batch": batch, "error_code": ""}
        except media.MediaError as exc:
            # 解码器已执行 kill 和有界等待。保留句柄，下一次准入前再尝试回收。
            self._media_failure(exc, online_context=context)
            context.log("error", "Telegram 媒体处理失败：%s" % exc.code)
            raise
        except online.BotError as exc:
            if use_account:
                account.clear_session_if_revoked(context, exc)
            context.log("error", "Telegram 贴纸包导入失败：%s" % exc.code)
            return {"packs": [], "totals": {}, "batch": batch, "retry": retry or {}, "error_code": exc.code}
        finally:
            self._context = None

    def inspect(self, context, arguments):
        # 校验当前授权；无效时仅返回常见目录的文本提示。
        context.check_cancelled()
        grant = arguments.get("tdata_path", context.settings.get("tdata_path", ""))
        try:
            path = context.resolve_path(grant, "read") if grant else ""
        except (RpcError, ValueError, KeyError):
            path = ""
        valid = is_valid_tdata(path)
        return {
            "path": path,
            "valid": valid,
            "error_code": "" if valid else ("invalid_tdata" if grant else "no_tdata"),
            "error": "" if valid else "请选择 Telegram Desktop 的 tdata 目录。",
            "candidates": [] if valid else tdata_candidates(),
        }

    def pick_path(self, context, arguments):
        # 返回显式选择的授权，由向导发起只读检测。
        result = context.call("dialog@1", "pick_path", {
            "kind": "directory", "mode": "read", "setting": "tdata_path"})
        paths = result.get("grants", [])
        if not paths:
            return {"cancelled": True}
        return paths[0]

    def pick_tool(self, context, arguments):
        # 用户显式选取本机工具文件；插件不安装或下载。
        result = context.call("dialog@1", "pick_path", {
            "kind": "file", "mode": "execute", "setting": "ffmpeg_path"})
        paths = result.get("grants", [])
        if not paths:
            return {"cancelled": True}
        grant = paths[0]["grant_id"]
        if not _check_ffmpeg(context.resolve_path(grant, "execute")):
            return {
                "error": "请选择有效的 ffmpeg 绝对文件路径",
                "error_code": "no_ffmpeg",
            }
        return {"grant_id": grant, "display_path": paths[0]["display_path"]}

    def save_settings(self, context, arguments):
        # 设置 schema 在公共边界验证，密码不属于配置字段。
        return context.call("config@1", "patch", {"patch": arguments})

    def __init__(self):
        # 每个实例只持有本插件的进度及活动进程。
        self._state = deepcopy(_TG_STATE)
        self._lock = RLock()
        self._context = None
        self._log = logger
        self._ffmpeg_path = ""
        self._processes = set()
        self._process_dirs = {}
        self._t0 = None

    def _update_tg(self, **kw):
        with self._lock:
            self._refresh_tg_elapsed()
            self._state.update(kw)
            snapshot = dict(self._state)
        if self._context:
            self._context.report(snapshot)

    def _refresh_tg_elapsed(self):
        if self._t0 is not None and self._state.get("status") in (
            "scanning",
            "loading_key",
            "decrypting",
            "converting",
            "deduping",
            "importing",
        ):
            self._state["elapsed_s"] = int(time.monotonic() - self._t0)

    def get_tg_progress(self):
        with self._lock:
            self._refresh_tg_elapsed()
            return dict(self._state)

    def _check_cancel(self):
        # 公共取消异常由同步任务传播，不另启宿主运行时。
        if self._context:
            self._context.check_cancelled()

    def _reset_state(self):
        self._t0 = None
        self._update_tg(
            status="idle",
            progress=0,
            message="",
            error="",
            error_code="",
            total=0,
            done=0,
            imported=0,
            linked=0,
            already_member=0,
            rejected=0,
            convert_failed=0,
            skipped_static=0,
            elapsed_s=0,
        )
        self._drain_processes()

    def _drain_processes(self):
        # 一个进程未退出时仍要尝试回收其他进程。
        failure = None
        for proc in tuple(self._processes):
            try:
                self._reap_proc(proc)
            except TelegramError as error:
                failure = error
        if failure:
            raise failure

    def _reap_proc(self, proc, timeout=5):
        """集中回收子进程：kill 后无条件 wait 回收，实际退出后才从活动集合移除"""
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            # kill 后无条件 wait：真实子进程需 wait 才能回收（避免 zombie）
            try:
                proc.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()  # 二次 SIGKILL 兜底，确保尽快退出
                except Exception:
                    pass
                try:
                    proc.wait(timeout=timeout)
                except Exception:
                    pass
        # 仅进程实际退出才从集合移除；未退出则保留（可被后续 cancel terminate）
        if proc.poll() is not None:
            with self._lock:
                self._processes.discard(proc)
                folder = self._process_dirs.pop(proc, None)
            if proc.stdout:
                proc.stdout.close()
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
        else:
            self._update_tg(
                status="error",
                error_code="process_not_drained",
                error="ffmpeg 尚未退出，不能完成任务",
            )
            raise TelegramError("process_not_drained", "ffmpeg 尚未退出，不能完成任务")

    def _media_failure(self, error, online_context=None):
        # 在转换线程内登记残留进程，即使主线程已取消、不再读取 future。
        if error.code == "process_not_drained":
            with self._lock:
                self._processes.add(error.process)
                if folder := getattr(error, "workspace", None):
                    self._process_dirs[error.process] = folder
            if online_context is not None:
                online_context.report({"status": "error", "error_code": error.code})
            raise TelegramError(error.code, "FFmpeg 尚未退出，不能完成任务")
        return error.code

    def _probe_webm(self, enabled):
        # 仅有 WebM 候选时按本次授权检测一次。
        if not enabled:
            return "webm_disabled"
        grant = self._context.settings.get("ffmpeg_path", "")
        try:
            self._ffmpeg_path = self._context.resolve_path(grant, "execute") if grant else ""
        except (RpcError, ValueError, KeyError):
            return "no_ffmpeg"
        try:
            media.check_ffmpeg(self._ffmpeg_path, check_cancelled=self._check_cancel)
        except media.MediaError as error:
            return self._media_failure(error)
        return ""

    def _prepare_file(self, path, webm_error):
        # 输入与产物只在任务目录内，原格式直接复用已校验的文件。
        self._check_cancel()
        if path.suffix == ".webm" and webm_error:
            return None, webm_error
        settings = self._context.settings
        try:
            ext, data = media.convert_media(
                path.read_bytes(),
                workspace=path.parent,
                ffmpeg_path=self._ffmpeg_path,
                output_format=settings.get("output_format", "webp"),
                quality=settings.get("quality", "standard"),
                check_cancelled=self._check_cancel,
            )
            target = path.with_suffix(ext)
            if target != path:
                target.write_bytes(data)
            return str(target), ""
        except media.MediaError as error:
            return None, self._media_failure(error)
        except OSError:
            return None, "media_io_error"

    def _prepare_files(self, paths, convert_webm, failures):
        # 以两个并行转换限制帧缓存峰值，按缓存输入顺序交给图库。
        total = len(paths) + len(failures)
        self._update_tg(
            status="converting", message="正在处理贴纸...", progress=0,
            done=len(failures), total=total, convert_failed=len(failures),
        )
        ready = [None] * len(paths)
        try:
            webm_error = ""
            if any(path.suffix == ".webm" for path in paths):
                webm_error = self._probe_webm(convert_webm)
            executor = ThreadPoolExecutor(max_workers=2)
            futures = {}
            try:
                for index, path in enumerate(paths):
                    self._check_cancel()
                    futures[executor.submit(self._prepare_file, path, webm_error)] = index
                for done, future in enumerate(as_completed(futures), len(failures) + 1):
                    self._check_cancel()
                    ready[futures[future]], code = future.result()
                    if code:
                        failures.append(code)
                    self._update_tg(
                        progress=done * 100 // total, done=done,
                        convert_failed=len(failures), message=f"正在处理贴纸: {done}/{total}",
                    )
            finally:
                executor.shutdown(wait=True, cancel_futures=True)
        finally:
            self._drain_processes()
            for path in paths:
                if path.suffix in (".tgs", ".webm"):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        self._log.warning("tg import: 临时媒体待工作区回收")
        self._check_cancel()
        return [path for path in ready if path]

    def _tg_worker(self, import_callback, tdata_path, passcode, convert_webm):
        """解密本地缓存，处理可用媒体后分批入库。"""
        try:
            self._update_tg(
                status="scanning", message="正在检测 Telegram Desktop 数据目录..."
            )
            self._check_cancel()
            key_path = _local_key_path(tdata_path)
            if key_path is None:
                self._update_tg(
                    status="error",
                    error_code="invalid_tdata" if tdata_path else "no_tdata",
                    error="请选择有效的 Telegram Desktop tdata 目录。",
                )
                return
            self._update_tg(status="loading_key", message="正在加载解密密钥...")
            self._check_cancel()
            try:
                local_key = read_local_key(key_path, passcode)
            except TelegramError:
                raise
            except Exception:
                self._log.error("tg import: 密钥加载失败")
                self._update_tg(
                    status="error",
                    error_code="bad_key",
                    error=(
                        "密钥加载失败"
                        "（若 Telegram Desktop 设置了本地密码，需要提供正确密码）"
                    ),
                )
                return
            cache_dirs = []
            user_data = Path(tdata_path) / "user_data"
            for p in (user_data / "cache", user_data / "media_cache"):
                if not _is_link(user_data) and not _is_link(p) and p.is_dir():
                    cache_dirs.append(p)
            if not cache_dirs:
                self._log.error("tg import: 未找到缓存目录")
                self._update_tg(
                    status="error", error_code="no_cache", error="未找到缓存目录"
                )
                return
            all_files = []
            for cache_dir in cache_dirs:
                for root, dirs, files in os.walk(cache_dir):
                    self._check_cancel()
                    dirs[:] = [
                        name for name in dirs if not _is_link(Path(root) / name)
                    ]
                    for name in files:
                        if name in ("version", "binlog", "maps", "maps0", "maps1"):
                            continue
                        path = os.path.join(root, name)
                        if not _is_link(path) and os.path.isfile(path):
                            all_files.append(path)
            total_files = len(all_files)
            self._t0 = time.monotonic()
            self._update_tg(
                status="decrypting",
                message="正在解密缓存文件...",
                total=total_files,
                done=0,
            )
            self._check_cancel()
            temp_dir = str(Path(self._context.workspace) / "telegram")
            os.makedirs(temp_dir, exist_ok=True)
            decrypted_paths = []
            failures = []
            for i, fpath in enumerate(all_files):
                self._check_cancel()
                try:
                    with open(fpath, "rb") as f:
                        magic = f.read(4)
                    if magic == b"TDEF":
                        data = decrypt_tdef_file(fpath, local_key)
                    elif magic == b"TDF$":
                        data = decrypt_tdf_file(fpath, local_key)
                    else:
                        continue
                    ext = detect_extension(data)
                    if not ext:
                        continue
                    if len(data) > media.MAX_BYTES:
                        failures.append("media_limit")
                        continue
                    out_path = Path(temp_dir) / f"tg_{i}{ext}"
                    try:
                        out_path.write_bytes(data)
                    except OSError:
                        failures.append("media_io_error")
                        continue
                    decrypted_paths.append(out_path)
                except (TaskCancelled, TelegramError):
                    raise
                except Exception as e:
                    self._log.debug(f"skip {fpath}: {e}")
                finally:
                    pct = int((i + 1) / total_files * 100) if total_files > 0 else 100
                    self._update_tg(
                        progress=pct,
                        done=i + 1,
                        message=f"正在解密: {i + 1}/{total_files}",
                    )
            if not decrypted_paths and not failures:
                self._update_tg(
                    status="done", message="未找到表情包文件", total=0, done=0
                )
                return
            decrypted_paths = self._prepare_files(decrypted_paths, convert_webm, failures)
            convert_failed = len(failures)
            # 按固定顺序列出处理建议，避免线程完成顺序改变首要错误。
            failed_codes = set(failures)
            codes = [code for code in _MEDIA_ERRORS if code in failed_codes]
            reasons = "、".join(_MEDIA_ERRORS[code] for code in codes)
            skipped_static = 0
            if decrypted_paths:
                self._update_tg(
                    status="deduping",
                    message="正在去重动态表情的静态版本...",
                    progress=0,
                    done=0,
                    total=len(decrypted_paths),
                )
                decrypted_paths, skipped_static = dedup_static_against_animated(
                    decrypted_paths, check_cancelled=self._context.check_cancelled
                )
            if not decrypted_paths:
                self._update_tg(
                    status="error",
                    error_code=codes[0],
                    error=reasons,
                    message="没有可导入的贴纸",
                    total=convert_failed,
                    done=convert_failed,
                    convert_failed=convert_failed,
                    skipped_static=skipped_static,
                )
                return
            self._update_tg(
                status="importing",
                message="正在导入表情包...",
                progress=0,
                done=0,
                total=len(decrypted_paths),
            )
            self._check_cancel()
            total = len(decrypted_paths)
            counts = dict.fromkeys(("imported", "linked", "already_member", "rejected"), 0)
            batch = 20
            for i in range(0, total, batch):
                self._check_cancel()
                chunk = decrypted_paths[i : i + batch]
                for status in import_callback(chunk, i):
                    counts[status] += 1
                self._update_tg(
                    status="importing",
                    message=f"正在导入: {min(i + batch, total)}/{total}",
                    progress=int(min(i + batch, total) / total * 100),
                    done=min(i + batch, total),
                    **counts,
                )
                self._check_cancel()
            msg = (f"导入完成，新增 {counts['imported']}，复用 {counts['linked']}，"
                   f"组内已有 {counts['already_member']}，拒绝 {counts['rejected']}")
            if convert_failed:
                msg += f"（跳过 {convert_failed} 个文件，{reasons}）"
            if skipped_static:
                msg += f"（跳过 {skipped_static} 个动态表情的静态版本）"
            self._update_tg(
                status="done",
                message=msg,
                progress=100,
                done=total,
                **counts,
                convert_failed=convert_failed,
                skipped_static=skipped_static,
            )
        except TaskCancelled:
            self._update_tg(status="cancelled", message="已取消")
            raise
        except TelegramError as error:
            self._log.error("tg import error: %s", error.code)
            self._update_tg(status="error", error_code=error.code, error=str(error))
        except Exception:
            self._log.error("tg import error: import_failed")
            self._update_tg(
                status="error",
                error_code="import_failed",
                error="导入失败，请检查所选目录、缓存文件或重试",
            )

    def _submit(self, group, paths, offset):
        # 同一任务跨批次复用宿主签发的父子组身份。
        root = Path(self._context.workspace).resolve()
        items = [
            {
                "path": Path(path).resolve().relative_to(root).as_posix(),
                "original_name": Path(path).stem,
                "client_id": str(position + 1),
                "position": position,
            }
            for position, path in enumerate(paths, offset)
        ]
        result = self._context.call(
            "library.import@1", "import_grouped_batch", {**group, "items": items}
        )
        rows = result.get("results") if isinstance(result, dict) else None
        invalid = TelegramError("invalid_import_result", "图库返回了无效的导入结果")
        if not isinstance(rows, list) or len(rows) != len(items):
            raise invalid
        statuses = []
        for row, item in zip(rows, items):
            if not isinstance(row, dict) or row.get("client_id") != item["client_id"]:
                raise invalid
            status = row.get("status")
            if status != "rejected" and (
                status not in ("imported", "linked", "already_member")
                or type(row.get("meme_id")) is not int or row["meme_id"] <= 0
            ):
                raise invalid
            statuses.append(status)
        if any(status != "rejected" for status in statuses):
            for key in ("batch_token", "collection_token"):
                if not isinstance(result.get(key), str) or not result[key]:
                    raise invalid
                group[key] = result[key]
            group["collection_path"] = result["collection_path"]
        return statuses

    def run_import(self, context, arguments):
        # 宿主拥有任务生命周期；本回调直到转换进程排空才返回。
        context.log("info", "Telegram 本地缓存导入任务开始")
        context.check_cancelled()
        self._context = context
        try:
            self._reset_state()
            if not context.supports("library.import@1/import_grouped_batch"):
                context.log("error", "宿主不支持 Telegram 分组导入")
                self._update_tg(status="error", error_code="grouped_import_unsupported",
                                error="请升级宿主以支持分组导入")
                return self.get_tg_progress()
            group = {"collection_path": [online.batch_name(), "本地缓存"]}
            tdata = context.resolve_path(context.settings.get("tdata_path", ""), "read")
            self._tg_worker(
                lambda paths, offset: self._submit(group, paths, offset),
                tdata,
                arguments.get("passcode", ""),
                context.settings.get("convert_webm", True),
            )
            if self._processes:
                raise TelegramError("process_not_drained", "FFmpeg 尚未退出，不能完成任务")
            context.check_cancelled()
            context.log("info", "Telegram 本地缓存导入完成")
            return self.get_tg_progress()
        except TaskCancelled:
            context.log("info", "Telegram 本地缓存导入任务已取消")
            if self._state["status"] != "cancelled":
                self._update_tg(status="cancelled", message="已取消")
            raise
        except Exception:
            context.log("error", "Telegram 本地缓存导入任务失败")
            raise
        finally:
            self._context = None
            self._ffmpeg_path = ""


def create_plugin():
    # A fresh factory result has independent state and active child inventory.
    return TelegramProvider()
