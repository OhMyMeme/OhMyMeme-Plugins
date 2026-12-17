import json
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, local
from urllib.parse import urlsplit

from ohmymeme_plugin_sdk import TaskCancelled

_NAME = r"[a-z][a-z0-9_]{0,63}"
_LINK = re.compile(
    rf"(?:(?:https?://)?(?:t|telegram)\.me/addstickers/({_NAME})/?|"
    rf"tg://addstickers\?set=({_NAME})|({_NAME}))",
    re.ASCII | re.IGNORECASE,
)
_API = "https://api.telegram.org"
_MAX_JSON = 2 * 1024 * 1024
_MAX_FILE = 20 * 1024 * 1024


class BotError(RuntimeError):
    # 只传播内部错误码，避免回显请求 URL、代理或服务端描述。
    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def parse_sets(text):
    """返回按首次出现排序的短名和无效行号（从 1 开始）。"""
    names = {}
    invalid = []
    for number, line in enumerate(text.splitlines(), 1):
        if not (value := line.strip()):
            continue
        match = _LINK.fullmatch(value)
        if not match:
            invalid.append(number)
            continue
        name = next(group for group in match.groups() if group)
        names.setdefault(name.lower(), name)
    return list(names.values()), invalid


class _HttpClient:
    # 直接使用单次传输，避开 Client 的完整 URL 日志、重定向和环境代理。
    def __init__(self, proxy):
        try:
            import httpx

            self.httpx = httpx
            self.transport = httpx.HTTPTransport(proxy=proxy, trust_env=False)
        except ImportError:
            raise BotError("no_httpx_socks") from None
        except Exception:
            raise BotError("invalid_proxy") from None

    # 仅发送一次 GET，按块原样读取，禁止自动解压。
    def get(self, url, params):
        request = self.httpx.Request(
            "GET",
            url,
            params=params,
            headers={"Accept-Encoding": "identity"},
            extensions={"timeout": self.httpx.Timeout(15, connect=10).as_dict()},
        )
        return self.transport.handle_request(request)

    # 释放连接池。
    def close(self):
        self.transport.close()


def _size(value, limit):
    # 同时检查 Telegram 元数据和响应长度。
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or value < 0:
        raise BotError("invalid_size")
    if value > limit:
        raise BotError("too_large")
    return value


def _decode(data, status, retry):
    # 限流优先使用 Bot API 的秒数，网关限流回退到响应头。
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        if status < 400:
            raise BotError("invalid_response")
        body = {}
    code = status if status >= 400 else body.get("error_code")
    if code == 429:
        params = body.get("parameters")
        if isinstance(params, dict):
            retry = params.get("retry_after", retry)
        if not re.fullmatch(r"[0-9]{1,10}", str(retry)):
            raise BotError("rate_limited")
        raise BotError("rate_limited", max(1, int(retry)))
    if code in (401, 403):
        raise BotError("unauthorized")
    if type(code) is int and 500 <= code <= 599:
        raise BotError("server_error")
    if code or body.get("ok") is not True:
        raise BotError("request_failed")
    if not isinstance(body.get("result"), dict):
        raise BotError("invalid_response")
    return body["result"]


class BotClient:
    # 注入客户端由调用方持有，get(url, params) 必须返回未跟随跳转的流响应。
    def __init__(self, token, context, *, proxy=None, client=None):
        if not isinstance(token, str) or not re.fullmatch(
            r"[0-9]+:[\w-]+", token, re.ASCII
        ):
            raise BotError("invalid_token")
        if proxy:
            try:
                parts = urlsplit(proxy)
                valid = (
                    parts.scheme in ("http", "https", "socks5", "socks5h")
                    and parts.hostname
                    and parts.port != 0
                    and parts.path in ("", "/")
                    and not parts.query
                    and not parts.fragment
                )
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise BotError("invalid_proxy")
        self._token = token
        self._context = context
        self._owned = client is None
        self._client = _HttpClient(proxy or None) if self._owned else client
        self._resume = 0
        self._resume_lock = Lock()
        self._worker = local()

    # 单个任务共享客户端和限流时间。
    def __enter__(self):
        return self

    # 保留取消及业务错误，禁止底层关闭异常泄密。
    def __exit__(self, exc_type, exc, tb):
        if self._owned:
            try:
                self._client.close()
            except Exception:
                if exc_type is None:
                    raise BotError("network_error") from None

    # 关闭生成器只停止本轮线程，不影响下一包。
    def _check(self):
        self._context.check_cancelled()
        stop = getattr(self._worker, "stop", None)
        if stop is not None and stop.is_set():
            raise TaskCancelled()

    # 并发响应只延长等待时间，短退避不得提前解除限流。
    def _defer(self, seconds):
        with self._resume_lock:
            self._resume = max(self._resume, time.monotonic() + seconds)

    # 每次尝试都从零开始，下载失败不留半成品。
    def _request(self, url, params=None, *, suffix=None, expected=None):
        retries = 0
        limits = 0
        wait_until = time.monotonic() + 300
        while True:
            while True:
                self._check()
                with self._resume_lock:
                    if self._resume > wait_until:
                        raise BotError("rate_limited")
                    remaining = self._resume - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.1))
            try:
                return self._once(url, params, suffix, expected)
            except TaskCancelled:
                raise
            except BotError as error:
                if error.retry_after is not None:
                    self._defer(error.retry_after)
                    if limits >= 3:
                        raise
                    limits += 1
                    continue
                if error.code != "server_error":
                    raise
                failure = error
            except Exception:
                failure = BotError("network_error")
            if retries >= 3:
                raise failure
            self._defer(2**retries)
            retries += 1

    # 下载路径完全由工作区和本地随机名决定。
    def _once(self, url, params, suffix, expected):
        path = None
        try:
            with closing(self._client.get(url, params)) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise BotError("redirect_refused")
                if 500 <= status <= 599:
                    raise BotError("server_error")
                if status != 200 and status < 400:
                    raise BotError("invalid_response")
                if status != 200 or suffix is None:
                    data = bytearray()
                    self._read(response, data.extend, _MAX_JSON)
                    return _decode(data, status, response.headers.get("retry-after"))
                with NamedTemporaryFile(
                    dir=self._context.workspace, suffix=suffix, delete=False
                ) as output:
                    path = Path(output.name)
                    count = self._read(response, output.write, _MAX_FILE)
                    if not count or (expected is not None and count != expected):
                        raise BotError("invalid_size")
            return path.name
        except BaseException:
            if path is not None:
                path.unlink(missing_ok=True)
            raise

    # 响应长度缺失或不可信时仍逐块限制，末块后复核取消。
    def _read(self, response, write, limit):
        declared = _size(response.headers.get("content-length"), limit)
        count = 0
        for chunk in response.iter_raw():
            self._check()
            count += len(chunk)
            if count > limit:
                raise BotError("too_large")
            write(chunk)
        self._check()
        if declared is not None and count != declared:
            raise BotError("invalid_size")
        return count

    # 仅向固定 API 发送短名或文件 ID。
    def _api(self, method, **params):
        return self._request(f"{_API}/bot{self._token}/{method}", params)

    def get_sticker_set(self, name):
        """获取单包，保留原始顺序及 Emoji，文件 ID 仅供任务内部下载。"""
        if not re.fullmatch(_NAME, name, re.ASCII | re.IGNORECASE):
            raise BotError("invalid_name")
        result = self._api("getStickerSet", name=name)
        kind = result.get("sticker_type", "regular")
        if kind not in ("regular", "mask"):
            raise BotError("unsupported_set")
        items = result.get("stickers")
        if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
            raise BotError("invalid_response")
        title = result.get("title")
        return {
            "name": name,
            "title": title.strip() or name if isinstance(title, str) else name,
            "sticker_type": kind,
            "stickers": [
                {
                    "file_id": item.get("file_id"),
                    "file_size": item.get("file_size"),
                    "emoji": (
                        item.get("emoji") if isinstance(item.get("emoji"), str) else ""
                    ),
                    "is_animated": item.get("is_animated") is True,
                    "is_video": item.get("is_video") is True,
                }
                for item in items
            ],
        }

    def preview(self, text):
        """逐包预览，动图和视频分别计数，仅返回展示字段。"""
        names, invalid = parse_sets(text)
        packs = []
        errors = []
        for name in names:
            self._check()
            try:
                pack = self.get_sticker_set(name)
            except BotError as error:
                errors.append({"name": name, "code": error.code})
                continue
            items = pack["stickers"]
            packs.append(
                {
                    "name": name,
                    "title": pack["title"],
                    "count": len(items),
                    "animated": sum(item["is_animated"] for item in items),
                    "video": sum(item["is_video"] for item in items),
                }
            )
        return {"packs": packs, "invalid_lines": invalid, "errors": errors}

    # 单张失败可继续处理，取消通知同一轮正在等待或读取的线程。
    def _download_one(self, sticker, stop):
        self._worker.stop = stop
        try:
            self._check()
            return sticker, self.download(sticker), ""
        except TaskCancelled:
            stop.set()
            raise
        except BotError as error:
            return sticker, "", error.code

    def download_ordered(self, stickers):
        """按输入顺序交付贴纸、相对路径和错误码，提前退出时调用 close()。"""
        source = iter(stickers)
        stop = Event()
        pending = deque()
        pool = ThreadPoolExecutor(max_workers=4)
        try:
            while True:
                self._check()
                if stop.is_set():
                    raise TaskCancelled()
                while len(pending) < 4:
                    try:
                        sticker = next(source)
                    except StopIteration:
                        break
                    pending.append(pool.submit(self._download_one, sticker, stop))
                if not pending:
                    return
                result = pending[0].result()
                self._check()
                if stop.is_set():
                    raise TaskCancelled()
                pending.popleft()
                yield result
        finally:
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            for future in pending:
                if not future.cancelled() and future.exception() is None:
                    _, path, _ = future.result()
                    if path:
                        (Path(self._context.workspace) / path).unlink(missing_ok=True)

    def download(self, sticker):
        """下载单张并返回工作区相对路径，成功文件交调用方管理。"""
        file_id = sticker.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            raise BotError("invalid_file_id")
        expected = _size(sticker.get("file_size"), _MAX_FILE)
        info = self._api("getFile", file_id=file_id)
        size = _size(info.get("file_size"), _MAX_FILE)
        if size is not None and expected is not None and size != expected:
            raise BotError("invalid_size")
        path = info.get("file_path")
        if not isinstance(path, str) or not re.fullmatch(
            r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", path
        ):
            raise BotError("invalid_file_path")
        suffix = ".tgs" if sticker.get("is_animated") else ".webp"
        if sticker.get("is_video"):
            suffix = ".webm"
        return self._request(
            f"{_API}/file/bot{self._token}/{path}",
            suffix=suffix,
            expected=size if size is not None else expected,
        )
