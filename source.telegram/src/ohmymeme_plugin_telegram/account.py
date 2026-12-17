import asyncio
import hashlib
import importlib.util
import inspect
import json
import re
import time
from collections import deque
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from ohmymeme_plugin_sdk import TaskCancelled

from .bot import BotError, parse_sets

_MAX_FILE = 20 * 1024 * 1024
_MAX_ARCHIVED_PAGES = 50
_ARCHIVED_PAGE_SIZE = 100
_POLL_SLICE = 0.1
_MAX_WAIT_SECONDS = 300
_API_HASH_RE = re.compile(r"[0-9a-fA-F]{32}", re.ASCII)
_API_ID_RE = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_PHONE_RE = re.compile(r"\+?[0-9]{5,20}", re.ASCII)
_REVOKED_ERRORS = frozenset(
    {
        "AuthKeyUnregisteredError",
        "AuthKeyInvalidError",
        "AuthKeyDuplicatedError",
        "SessionRevokedError",
        "SessionExpiredError",
        "UserDeactivatedError",
        "UserDeactivatedBanError",
        "UnauthorizedError",
    }
)


class AccountError(BotError):
    # 继承 BotError 以复用 online.py 逐包与顶层错误处理，绝不回显敏感原文。
    pass


def _load_telethon():
    # 惰性导入 Telethon，缺少依赖时保持本地缓存和 Bot 模式可用。
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        from telethon.tl.functions.messages import (
            GetAllStickersRequest,
            GetArchivedStickersRequest,
            GetStickerSetRequest,
            SearchStickerSetsRequest,
        )
        from telethon.tl.types import (
            DocumentAttributeSticker,
            InputStickerSetShortName,
        )
    except ImportError:
        raise AccountError("no_telethon") from None
    return SimpleNamespace(
        TelegramClient=TelegramClient,
        StringSession=StringSession,
        GetAllStickersRequest=GetAllStickersRequest,
        GetArchivedStickersRequest=GetArchivedStickersRequest,
        SearchStickerSetsRequest=SearchStickerSetsRequest,
        GetStickerSetRequest=GetStickerSetRequest,
        InputStickerSetShortName=InputStickerSetShortName,
        DocumentAttributeSticker=DocumentAttributeSticker,
    )


def _ensure_proxy_support():
    # Telethon 代理依赖 python-socks 或 PySocks，缺失时在建连前失败。
    if (
        importlib.util.find_spec("python_socks") is None
        and importlib.util.find_spec("socks") is None
    ):
        raise AccountError("no_socks_proxy")


def parse_proxy(proxy_url):
    """解析并校验账号模式代理地址，返回 Telethon 代理字典或 None。"""
    if not proxy_url:
        return None
    if not isinstance(proxy_url, str):
        raise AccountError("invalid_proxy")
    try:
        parts = urlsplit(proxy_url)
        port = parts.port
    except (TypeError, ValueError):
        raise AccountError("invalid_proxy") from None
    if parts.scheme == "https":
        raise AccountError("unsupported_proxy")
    if (
        parts.scheme not in ("http", "socks5", "socks5h")
        or not parts.hostname
        or port == 0
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise AccountError("invalid_proxy")
    if port is None:
        port = 80 if parts.scheme == "http" else 1080
    if not 1 <= port <= 65535:
        raise AccountError("invalid_proxy")
    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    return {
        "proxy_type": "http" if parts.scheme == "http" else "socks5",
        "addr": parts.hostname,
        "port": port,
        "rdns": parts.scheme != "socks5",
        "username": username,
        "password": password,
    }


def _credentials(settings):
    # 校验并解析 Telegram API ID / API Hash，并生成用于绑定待验状态的摘要。
    raw_id = settings.get("api_id", "")
    raw_hash = settings.get("api_hash", "")
    if not isinstance(raw_id, str) or not isinstance(raw_hash, str):
        raise AccountError("invalid_api_credentials")
    text_id = raw_id.strip()
    text_hash = raw_hash.strip()
    if not _API_ID_RE.fullmatch(text_id) or not _API_HASH_RE.fullmatch(text_hash):
        raise AccountError("invalid_api_credentials")
    api_id = int(text_id)
    if api_id <= 0 or api_id >= 2**63:
        raise AccountError("invalid_api_credentials")
    cred_hash = hashlib.sha256(f"{api_id}:{text_hash}".encode()).hexdigest()
    return api_id, text_hash, cred_hash


def _validate_phone(phone):
    # 规范化并校验手机号格式，异常时不回显输入。
    if not isinstance(phone, str):
        raise AccountError("invalid_phone")
    cleaned = re.sub(r"[\s-]+", "", phone.strip())
    if not _PHONE_RE.fullmatch(cleaned):
        raise AccountError("invalid_phone")
    return cleaned


def _size(value, limit):
    # 校验文档大小，避免过大或非法字节数进入下载。
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise AccountError("invalid_size")
    if value > limit:
        raise AccountError("too_large")
    return value


def _map_error(exc):
    # 将 Telethon 及网络异常折叠为稳定错误码，隔离敏感细节。
    if isinstance(exc, (TaskCancelled, AccountError)):
        return exc
    name = type(exc).__name__
    if name in ("FloodWaitError", "FloodError"):
        seconds = getattr(exc, "seconds", 1)
        wait = max(1, int(seconds)) if isinstance(seconds, (int, float)) else 1
        return AccountError("rate_limited", wait)
    if name in ("PhoneCodeInvalidError", "PhoneCodeEmptyError"):
        return AccountError("invalid_code")
    if name == "PhoneCodeExpiredError":
        return AccountError("code_expired")
    if name == "PhoneNumberBannedError":
        return AccountError("phone_banned")
    if name in ("PhoneNumberInvalidError", "PhoneNumberUnoccupiedError"):
        return AccountError("invalid_phone")
    if name == "PasswordHashInvalidError":
        return AccountError("invalid_password")
    if name in ("ApiIdInvalidError", "ApiIdPublishedFloodError"):
        return AccountError("invalid_api_credentials")
    if name in _REVOKED_ERRORS:
        return AccountError("session_revoked")
    if name == "StickersetInvalidError":
        return AccountError("request_failed")
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, OSError)):
        return AccountError("network_error")
    code = getattr(exc, "code", None)
    if name == "ServerError" or (type(code) is int and 500 <= code <= 599):
        return AccountError("server_error")
    if type(code) is int:
        return AccountError("request_failed")
    return AccountError("network_error")


def _load_pending(settings, cred_hash=None):
    # 解析受保护存储中的待完成登录阶段，凭据变更或损坏时视为失效。
    raw = settings.get("account_pending_auth", "")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("v") != 1
        or data.get("stage") not in ("code", "password")
        or not isinstance(data.get("session"), str)
        or not data["session"]
        or not isinstance(data.get("cred_hash"), str)
    ):
        return None
    if cred_hash is not None and data["cred_hash"] != cred_hash:
        return None
    if data["stage"] == "code" and (
        not isinstance(data.get("phone"), str)
        or not data["phone"]
        or not isinstance(data.get("phone_code_hash"), str)
        or not data["phone_code_hash"]
    ):
        return None
    return data


def _patch_secret(context, patch):
    # 所有会话与待验状态只经宿主 config@1 加密存储写入。
    context.call("config@1", "patch", {"patch": patch})


def _save_pending(context, payload):
    _patch_secret(
        context,
        {
            "account_pending_auth": {
                "operation": "set",
                "value": json.dumps(payload, separators=(",", ":")),
            }
        },
    )


def _clear_pending(context):
    _patch_secret(context, {"account_pending_auth": {"operation": "clear"}})


def _save_session(context, session_str):
    _patch_secret(
        context,
        {
            "account_session": {"operation": "set", "value": session_str},
            "account_pending_auth": {"operation": "clear"},
        },
    )


def _clear_session(context, *, clear_pending=True):
    patch = {"account_session": {"operation": "clear"}}
    if clear_pending:
        patch["account_pending_auth"] = {"operation": "clear"}
    _patch_secret(context, patch)


def clear_session_if_revoked(context, error):
    """会话被服务端吊销时尽力清理受保护存储中的失效会话。"""
    if getattr(error, "code", None) != "session_revoked":
        return
    try:
        if not context.cancelled():
            _clear_session(context, clear_pending=False)
    except Exception:
        pass


def _pack_summary(sticker_set, *, archived):
    # 将 Telethon StickerSet 投影为安全展示字段，跳过自定义 Emoji 包。
    if getattr(sticker_set, "emojis", False) is True:
        return None
    name = getattr(sticker_set, "short_name", None)
    if not isinstance(name, str) or parse_sets(name) != ([name], []):
        return None
    raw_title = getattr(sticker_set, "title", "")
    title = raw_title.strip() or name if isinstance(raw_title, str) else name
    raw_count = getattr(sticker_set, "count", 0)
    count = raw_count if type(raw_count) is int and raw_count >= 0 else 0
    return {
        "name": name,
        "title": title,
        "count": count,
        "archived": bool(archived),
    }


class AccountClient:
    """Telethon 账号直连客户端，兼容 online.import_packs 的获取与有序下载契约。"""

    def __init__(
        self,
        api_id,
        api_hash,
        session_str,
        context,
        *,
        proxy=None,
        backend=None,
        require_authorized=True,
    ):
        self._api_id = api_id
        self._api_hash = api_hash
        self._session_str = session_str or ""
        self._context = context
        self._proxy = proxy
        self._require_authorized = require_authorized
        if proxy is not None and backend is None:
            _ensure_proxy_support()
        self._backend = _load_telethon() if backend is None else backend
        self._loop = None
        self._client = None
        self._resume = 0.0
        self._documents = {}

    @classmethod
    def from_context(cls, context, *, backend=None):
        """从任务配置快照创建已登录账号客户端，不读取 Bot Token。"""
        context.check_cancelled()
        settings = context.settings
        session_str = settings.get("account_session", "")
        if not isinstance(session_str, str) or not session_str.strip():
            raise AccountError("unauthorized")
        api_id, api_hash, _ = _credentials(settings)
        proxy = parse_proxy(settings.get("proxy_url") or None)
        return cls(
            api_id,
            api_hash,
            session_str.strip(),
            context,
            proxy=proxy,
            backend=backend,
            require_authorized=True,
        )

    def __enter__(self):
        # 建立私有事件循环并在运行中的循环内构造和连接客户端。
        self._context.check_cancelled()
        self._loop = asyncio.new_event_loop()
        try:
            self._run(self._connect_async())
            return self
        except BaseException:
            self._close_resources(suppress_errors=True)
            raise

    def __exit__(self, exc_type, exc, tb):
        # 退出时始终断开连接并关闭私有循环，不覆盖业务或取消异常。
        self._close_resources(suppress_errors=exc_type is not None)

    def _build_client(self):
        # 强制使用内存 StringSession 且关闭静默 FloodWait 休眠。
        session = self._backend.StringSession(self._session_str)
        return self._backend.TelegramClient(
            session,
            self._api_id,
            self._api_hash,
            proxy=self._proxy,
            connection_retries=1,
            retry_delay=1,
            auto_reconnect=False,
            flood_sleep_threshold=0,
        )

    async def _connect_async(self):
        try:
            self._client = self._build_client()
            await self._client.connect()
            if self._require_authorized:
                authorized = await self._client.is_user_authorized()
                if not authorized:
                    raise AccountError("session_revoked")
        except Exception as exc:
            raise _map_error(exc) from None

    def _close_resources(self, *, suppress_errors):
        loop = self._loop
        client = self._client
        self._loop = None
        self._client = None
        self._documents.clear()
        if loop is None:
            return
        failure = None
        try:
            if client is not None and not loop.is_closed():

                async def disconnect_in_loop():
                    # Telethon 的 disconnect 为同步方法，须在运行中的事件循环内调用。
                    outcome = client.disconnect()
                    if inspect.isawaitable(outcome):
                        await outcome

                try:
                    loop.run_until_complete(asyncio.wait_for(disconnect_in_loop(), 5))
                except Exception as exc:
                    failure = _map_error(exc)
            if not loop.is_closed():
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True), 2
                        )
                    )
        except Exception as exc:
            if failure is None:
                failure = _map_error(exc)
        finally:
            if not loop.is_closed():
                loop.close()
        if failure is not None and not suppress_errors:
            raise failure

    def _run(self, coro):
        # 在私有事件循环执行协程并按短时间片轮询任务取消。
        self._context.check_cancelled()
        task = self._loop.create_task(coro)
        return self._wait_task(task)

    def _wait_task(self, task):
        # 等待指定 asyncio.Task 完成；取消时立即取消协程并等待清理。
        try:
            while True:
                self._context.check_cancelled()
                done, _ = self._loop.run_until_complete(
                    asyncio.wait({task}, timeout=_POLL_SLICE)
                )
                if done:
                    self._context.check_cancelled()
                    return task.result()
                if self._context.cancelled():
                    raise TaskCancelled()
        except BaseException:
            if not task.done():
                task.cancel()
                try:
                    self._loop.run_until_complete(
                        asyncio.wait_for(
                            asyncio.gather(task, return_exceptions=True), 2
                        )
                    )
                except Exception:
                    pass
            raise

    def _defer(self, seconds):
        # 多并发请求共享限流恢复时间，只延后不提前。
        self._resume = max(self._resume, time.monotonic() + seconds)

    async def _wait_resume(self, deadline):
        # 以短时间片等待退避或限流恢复，随时响应取消。
        while True:
            self._context.check_cancelled()
            if self._resume > deadline:
                raise AccountError("rate_limited")
            remaining = self._resume - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, _POLL_SLICE))

    async def _call_retry(self, factory):
        # 网络/服务端错误最多重试 3 次，限流按服务端秒数等待。
        retries = 0
        limits = 0
        deadline = time.monotonic() + _MAX_WAIT_SECONDS
        while True:
            await self._wait_resume(deadline)
            try:
                return await factory()
            except TaskCancelled:
                raise
            except Exception as exc:
                error = _map_error(exc)
                if error.retry_after is not None:
                    self._defer(error.retry_after)
                    if limits >= 3:
                        raise error from None
                    limits += 1
                    continue
                if error.code not in ("network_error", "server_error"):
                    raise error from None
                if retries >= 3:
                    raise error from None
                self._defer(2**retries)
                retries += 1

    async def _get_sticker_set_async(self, name):
        req = self._backend.GetStickerSetRequest(
            stickerset=self._backend.InputStickerSetShortName(short_name=name),
            hash=0,
        )
        return await self._call_retry(lambda: self._client(req))

    def get_sticker_set(self, name):
        """获取单包元数据及有序贴纸列表，文档引用仅保留在本次客户端内存中。"""
        if not isinstance(name, str) or parse_sets(name) != ([name], []):
            raise AccountError("invalid_name")
        try:
            result = self._run(self._get_sticker_set_async(name))
        except AccountError as error:
            clear_session_if_revoked(self._context, error)
            raise
        sticker_set = getattr(result, "set", None)
        documents = getattr(result, "documents", None)
        if sticker_set is None or not isinstance(documents, list):
            raise AccountError("invalid_response")
        if getattr(sticker_set, "emojis", False) is True:
            raise AccountError("unsupported_set")
        emoji_map = {}
        for pack in getattr(result, "packs", None) or ():
            emoticon = getattr(pack, "emoticon", "")
            if not isinstance(emoticon, str) or not emoticon.strip():
                continue
            for doc_id in getattr(pack, "documents", None) or ():
                emoji_map.setdefault(doc_id, emoticon)
        stickers = []
        attr_cls = getattr(self._backend, "DocumentAttributeSticker", None)
        for doc in documents:
            doc_id = getattr(doc, "id", None)
            if type(doc_id) is not int:
                raise AccountError("invalid_response")
            dc_id = getattr(doc, "dc_id", 0)
            file_id = f"{doc_id}:{dc_id if type(dc_id) is int else 0}"
            mime = getattr(doc, "mime_type", "") or ""
            emoji = emoji_map.get(doc_id, "")
            if not emoji:
                for attr in getattr(doc, "attributes", None) or ():
                    is_sticker_attr = (
                        isinstance(attr, attr_cls)
                        if isinstance(attr_cls, type)
                        else type(attr).__name__ == "DocumentAttributeSticker"
                    )
                    if is_sticker_attr:
                        alt = getattr(attr, "alt", "")
                        if isinstance(alt, str) and alt.strip():
                            emoji = alt
                            break
            self._documents[file_id] = doc
            stickers.append(
                {
                    "file_id": file_id,
                    "file_size": getattr(doc, "size", None),
                    "emoji": emoji,
                    "is_animated": mime == "application/x-tgsticker",
                    "is_video": mime == "video/webm",
                }
            )
        raw_title = getattr(sticker_set, "title", "")
        title = raw_title.strip() or name if isinstance(raw_title, str) else name
        kind = "mask" if getattr(sticker_set, "masks", False) is True else "regular"
        return {
            "name": name,
            "title": title,
            "sticker_type": kind,
            "stickers": stickers,
        }

    async def _download_once_async(self, doc, suffix, expected):
        path = None
        try:
            with NamedTemporaryFile(
                dir=self._context.workspace, suffix=suffix, delete=False
            ) as output:
                path = Path(output.name)
                count = 0
                async for chunk in self._client.iter_download(doc):
                    self._context.check_cancelled()
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise AccountError("invalid_response")
                    count += len(chunk)
                    if count > _MAX_FILE:
                        raise AccountError("too_large")
                    output.write(chunk)
                self._context.check_cancelled()
                if not count or (expected is not None and count != expected):
                    raise AccountError("invalid_size")
            return path.name
        except BaseException:
            if path is not None:
                path.unlink(missing_ok=True)
            raise

    async def _download_async(self, sticker):
        file_id = sticker.get("file_id")
        if not isinstance(file_id, str) or file_id not in self._documents:
            raise AccountError("invalid_file_id")
        doc = self._documents[file_id]
        expected = _size(sticker.get("file_size"), _MAX_FILE)
        suffix = ".tgs" if sticker.get("is_animated") else ".webp"
        if sticker.get("is_video"):
            suffix = ".webm"
        return await self._call_retry(
            lambda: self._download_once_async(doc, suffix, expected)
        )

    def download(self, sticker):
        """下载单张贴纸到任务工作区，返回相对文件名。"""
        return self._run(self._download_async(sticker))

    async def _download_one_async(self, sticker):
        try:
            self._context.check_cancelled()
            return sticker, await self._download_async(sticker), ""
        except TaskCancelled:
            raise
        except AccountError as error:
            clear_session_if_revoked(self._context, error)
            return sticker, "", error.code

    def download_ordered(self, stickers):
        """最多 4 并发下载并按输入顺序交付结果，提前退出时清理未消费文件。"""
        source = iter(stickers)
        pending = deque()
        try:
            while True:
                self._context.check_cancelled()
                while len(pending) < 4:
                    try:
                        sticker = next(source)
                    except StopIteration:
                        break
                    pending.append(
                        self._loop.create_task(self._download_one_async(sticker))
                    )
                if not pending:
                    return
                result = self._wait_task(pending[0])
                pending.popleft()
                yield result
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            if pending and self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.run_until_complete(
                        asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True), 2
                        )
                    )
                except Exception:
                    pass
            for task in pending:
                if task.done() and not task.cancelled() and task.exception() is None:
                    _, path, _ = task.result()
                    if path:
                        (Path(self._context.workspace) / path).unlink(missing_ok=True)

    async def _fetch_installed_async(self):
        req = self._backend.GetAllStickersRequest(hash=0)
        res = await self._call_retry(lambda: self._client(req))
        packs = []
        for item in getattr(res, "sets", None) or ():
            row = _pack_summary(item, archived=False)
            if row is not None:
                packs.append(row)
        return packs

    async def _fetch_archived_async(self):
        packs = []
        offset_id = 0
        for _ in range(_MAX_ARCHIVED_PAGES):
            self._context.check_cancelled()
            req = self._backend.GetArchivedStickersRequest(
                offset_id=offset_id,
                limit=_ARCHIVED_PAGE_SIZE,
                masks=False,
                emojis=False,
            )
            res = await self._call_retry(lambda: self._client(req))
            covered = getattr(res, "sets", None) or ()
            if not covered:
                break
            last_id = offset_id
            for entry in covered:
                sticker_set = getattr(entry, "set", entry)
                set_id = getattr(sticker_set, "id", None)
                if type(set_id) is int:
                    last_id = set_id
                row = _pack_summary(sticker_set, archived=True)
                if row is not None:
                    packs.append(row)
            if len(covered) < _ARCHIVED_PAGE_SIZE or last_id == offset_id:
                break
            offset_id = last_id
        return packs

    async def _search_packs_async(self, query):
        req = self._backend.SearchStickerSetsRequest(
            q=query, exclude_featured=False, hash=0
        )
        res = await self._call_retry(lambda: self._client(req))
        packs = []
        seen = set()
        names, _ = parse_sets(query)
        if len(names) == 1:
            try:
                exact = await self._get_sticker_set_async(names[0])
                sticker_set = getattr(exact, "set", None)
                if sticker_set is not None:
                    row = _pack_summary(
                        sticker_set,
                        archived=bool(getattr(sticker_set, "archived", False)),
                    )
                    if row is not None:
                        seen.add(row["name"].casefold())
                        packs.append(row)
            except AccountError as exc:
                if exc.code in ("session_revoked", "rate_limited"):
                    raise
        for entry in getattr(res, "sets", None) or ():
            sticker_set = getattr(entry, "set", entry)
            row = _pack_summary(
                sticker_set,
                archived=bool(getattr(sticker_set, "archived", False)),
            )
            if row is not None and row["name"].casefold() not in seen:
                seen.add(row["name"].casefold())
                packs.append(row)
        return packs

    def list_packs(self, *, scope="all", query=""):
        """获取已安装、归档或搜索结果中的贴纸包摘要列表。"""
        needle = query.strip() if isinstance(query, str) else ""
        if scope == "search":
            if not needle:
                raise AccountError("invalid_query")
            return self._run(self._search_packs_async(needle))
        if scope == "installed":
            packs = self._run(self._fetch_installed_async())
        elif scope == "archived":
            packs = self._run(self._fetch_archived_async())
        elif scope == "all":
            installed = self._run(self._fetch_installed_async())
            archived = self._run(self._fetch_archived_async())
            seen = {row["name"].casefold() for row in installed}
            packs = installed + [
                row for row in archived if row["name"].casefold() not in seen
            ]
        else:
            raise AccountError("invalid_selection")
        if needle:
            low = needle.casefold()
            packs = [
                row
                for row in packs
                if low in row["title"].casefold() or low in row["name"].casefold()
            ]
        return packs


def status(context):
    """返回账号凭据、已保存会话与待校验阶段的本地状态，不联网。"""
    settings = context.settings
    try:
        _, _, cred_hash = _credentials(settings)
        configured = True
    except AccountError:
        cred_hash = None
        configured = False
    session_str = settings.get("account_session", "")
    authorized = isinstance(session_str, str) and bool(session_str.strip())
    pending = _load_pending(settings, cred_hash) if configured else None
    return {
        "configured": configured,
        "authorized": authorized,
        "pending_stage": pending["stage"] if pending else "",
        "error_code": "",
    }


def send_code(context, phone, *, backend=None):
    """发送账号登录验证码并将待校验会话写入宿主受保护存储。"""
    try:
        context.check_cancelled()
        api_id, api_hash, cred_hash = _credentials(context.settings)
        cleaned = _validate_phone(phone)
        proxy = parse_proxy(context.settings.get("proxy_url") or None)
        with AccountClient(
            api_id,
            api_hash,
            "",
            context,
            proxy=proxy,
            backend=backend,
            require_authorized=False,
        ) as client:

            async def request_code():
                try:
                    sent = await client._client.send_code_request(cleaned)
                except Exception as exc:
                    raise _map_error(exc) from None
                code_hash = getattr(sent, "phone_code_hash", "")
                saved = client._client.session.save()
                if (
                    not isinstance(code_hash, str)
                    or not code_hash
                    or not isinstance(saved, str)
                    or not saved
                ):
                    raise AccountError("invalid_response")
                return code_hash, saved

            phone_code_hash, pending_session = client._run(request_code())
            context.check_cancelled()
            _save_pending(
                context,
                {
                    "v": 1,
                    "stage": "code",
                    "session": pending_session,
                    "phone": cleaned,
                    "phone_code_hash": phone_code_hash,
                    "cred_hash": cred_hash,
                },
            )
        return {"status": "code_sent", "error_code": "", "retry_after": 0}
    except AccountError as exc:
        return {
            "status": "error",
            "error_code": exc.code,
            "retry_after": exc.retry_after or 0,
        }


def sign_in(context, *, code="", password="", backend=None):
    """提交验证码或两步验证密码完成登录，成功仅持久化加密会话。"""
    try:
        context.check_cancelled()
        api_id, api_hash, cred_hash = _credentials(context.settings)
        proxy = parse_proxy(context.settings.get("proxy_url") or None)
        pending = _load_pending(context.settings, cred_hash)
        if pending is None:
            if context.settings.get("account_pending_auth"):
                _clear_pending(context)
            return {"status": "error", "error_code": "auth_expired", "retry_after": 0}
        clean_code = code.strip() if isinstance(code, str) else ""
        raw_password = password if isinstance(password, str) else ""
        if pending["stage"] == "code" and not clean_code:
            return {
                "status": "code_required",
                "error_code": "invalid_code",
                "retry_after": 0,
            }
        if pending["stage"] == "password" and not raw_password:
            return {
                "status": "password_required",
                "error_code": "password_required",
                "retry_after": 0,
            }
        with AccountClient(
            api_id,
            api_hash,
            pending["session"],
            context,
            proxy=proxy,
            backend=backend,
            require_authorized=False,
        ) as client:

            async def complete():
                stage = pending["stage"]
                pending_session = pending["session"]
                if stage == "code":
                    try:
                        await client._client.sign_in(
                            phone=pending["phone"],
                            code=clean_code,
                            phone_code_hash=pending["phone_code_hash"],
                        )
                    except Exception as exc:
                        if type(exc).__name__ == "SessionPasswordNeededError":
                            updated = client._client.session.save()
                            if not isinstance(updated, str) or not updated:
                                raise AccountError("invalid_response") from None
                            stage = "password"
                            pending_session = updated
                            if not raw_password:
                                return "password_required", updated, ""
                        else:
                            raise _map_error(exc) from None
                if stage == "password":
                    try:
                        await client._client.sign_in(password=raw_password)
                    except Exception as exc:
                        mapped = _map_error(exc)
                        if mapped.code == "invalid_password":
                            return "invalid_password", pending_session, mapped.code
                        raise mapped from None
                saved = client._client.session.save()
                if not isinstance(saved, str) or not saved:
                    raise AccountError("invalid_response")
                return "authorized", saved, ""

            outcome, session_str, error_code = client._run(complete())
            context.check_cancelled()
            if outcome in ("password_required", "invalid_password"):
                _save_pending(
                    context,
                    {
                        "v": 1,
                        "stage": "password",
                        "session": session_str,
                        "cred_hash": cred_hash,
                    },
                )
                return {
                    "status": "password_required",
                    "error_code": error_code,
                    "retry_after": 0,
                }
            _save_session(context, session_str)
            return {"status": "authorized", "error_code": "", "retry_after": 0}
    except AccountError as exc:
        if exc.code == "invalid_code":
            return {
                "status": "code_required",
                "error_code": exc.code,
                "retry_after": 0,
            }
        if exc.code == "code_expired":
            _clear_pending(context)
        if exc.code == "invalid_password":
            return {
                "status": "password_required",
                "error_code": exc.code,
                "retry_after": 0,
            }
        return {
            "status": "error",
            "error_code": exc.code,
            "retry_after": exc.retry_after or 0,
        }


def logout(context, *, backend=None):
    """尽力远端登出，并始终清除受保护存储中的会话与待验状态。"""
    context.check_cancelled()
    remote_revoked = False
    error_code = ""
    session_str = context.settings.get("account_session", "")
    if isinstance(session_str, str) and session_str.strip():
        try:
            api_id, api_hash, _ = _credentials(context.settings)
            proxy = parse_proxy(context.settings.get("proxy_url") or None)
            with AccountClient(
                api_id,
                api_hash,
                session_str.strip(),
                context,
                proxy=proxy,
                backend=backend,
                require_authorized=False,
            ) as client:

                async def do_logout():
                    try:
                        await client._client.log_out()
                    except Exception as exc:
                        raise _map_error(exc) from None

                client._run(do_logout())
                remote_revoked = True
        except TaskCancelled:
            raise
        except AccountError as exc:
            if exc.code == "session_revoked":
                remote_revoked = True
            else:
                error_code = exc.code
    context.check_cancelled()
    _clear_session(context, clear_pending=True)
    return {
        "logged_out": True,
        "remote_revoked": remote_revoked,
        "error_code": error_code,
    }


def list_packs(context, *, scope="all", query="", backend=None):
    """获取已安装/归档或搜索得到的贴纸包，失效会话自动清除。"""
    try:
        with AccountClient.from_context(context, backend=backend) as client:
            packs = client.list_packs(scope=scope, query=query)
        return {"packs": packs, "error_code": "", "retry_after": 0}
    except AccountError as exc:
        clear_session_if_revoked(context, exc)
        return {
            "packs": [],
            "error_code": exc.code,
            "retry_after": exc.retry_after or 0,
        }
