import ast
import asyncio
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(REPO / "packages/plugin-sdk/src"))

import ohmymeme_plugin_telegram as tg  # noqa: E402
from ohmymeme_plugin_sdk import (  # noqa: E402
    PluginContext,
    Registrar,
    TaskCancelled,
    ValidationError,
    load_descriptor,
)
from ohmymeme_plugin_telegram import account, online  # noqa: E402

API_ID = "123456"
API_HASH = "0123456789abcdef0123456789abcdef"
PROXY_URL = "socks5h://proxyuser:proxypass@127.0.0.1:1080"


class SessionPasswordNeededError(Exception):
    pass


class PhoneCodeInvalidError(Exception):
    pass


class PhoneCodeExpiredError(Exception):
    pass


class PasswordHashInvalidError(Exception):
    pass


class SessionRevokedError(Exception):
    pass


class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__(f"flood wait {seconds}")
        self.seconds = seconds


class StickersetInvalidError(Exception):
    pass


class ServerError(Exception):
    def __init__(self, code=503):
        super().__init__("internal server leak")
        self.code = code


class FakeStringSession:
    # 模拟 Telethon 内存会话，不接触任何磁盘文件。
    def __init__(self, value=""):
        self.value = value or ""

    def save(self):
        return self.value


class FakeGetAllStickersRequest:
    def __init__(self, hash=0):
        self.hash = hash


class FakeGetArchivedStickersRequest:
    def __init__(self, offset_id=0, limit=100, masks=False, emojis=False):
        self.offset_id = offset_id
        self.limit = limit
        self.masks = masks
        self.emojis = emojis


class FakeSearchStickerSetsRequest:
    def __init__(self, q="", exclude_featured=False, hash=0):
        self.q = q
        self.exclude_featured = exclude_featured
        self.hash = hash


class FakeGetStickerSetRequest:
    def __init__(self, stickerset, hash=0):
        self.stickerset = stickerset
        self.hash = hash


class FakeInputStickerSetShortName:
    def __init__(self, short_name):
        self.short_name = short_name


class FakeDocumentAttributeSticker:
    def __init__(self, alt=""):
        self.alt = alt


def make_png(color=(10, 20, 30, 255)):
    # 构造有效透明 PNG 供在线导入主链校验。
    buf = io.BytesIO()
    with Image.new("RGBA", (4, 4), color) as image:
        image.save(buf, format="PNG")
    return buf.getvalue()


class FakeTelethonState:
    # 集中管理假 Telegram 服务端状态，完全离线运行。
    def __init__(self):
        self.clients = []
        self.authorized = True
        self.code_hash = "secret-phone-code-hash"
        self.pending_session_value = "pending-session-token"
        self.auth_session_value = "authorized-session-token"
        self.send_code_error = None
        self.sign_in_errors = []
        self.logout_error = None
        self.connect_error = None
        self.installed = []
        self.archived_pages = {}
        self.search_results = []
        self.sticker_sets = {}
        self.payloads = {}
        self.download_errors = {}
        self.download_order = []
        self.download_delay = 0.0
        self.request_errors = {}
        self.send_code_delay = 0.0
        self.active_downloads = 0
        self.max_concurrent_downloads = 0
        self.logged_out_calls = 0

    def backend(self):
        state = self

        class FakeTelegramClient:
            def __init__(self, session, api_id, api_hash, **kwargs):
                self.session = session
                self.api_id = api_id
                self.api_hash = api_hash
                self.kwargs = kwargs
                self.connected = False
                self.disconnected = False
                state.clients.append(self)

            async def connect(self):
                if state.connect_error is not None:
                    raise state.connect_error
                self.connected = True

            async def disconnect(self):
                self.disconnected = True
                self.connected = False

            async def is_user_authorized(self):
                if isinstance(state.authorized, Exception):
                    raise state.authorized
                return state.authorized

            async def send_code_request(self, phone):
                if state.send_code_delay:
                    await asyncio.sleep(state.send_code_delay)
                if state.send_code_error is not None:
                    raise state.send_code_error
                self.session.value = state.pending_session_value
                return SimpleNamespace(phone_code_hash=state.code_hash)

            async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
                if state.sign_in_errors:
                    err = state.sign_in_errors.pop(0)
                    if err is not None:
                        if isinstance(err, SessionPasswordNeededError):
                            self.session.value = "password-stage-session-token"
                        raise err
                self.session.value = state.auth_session_value
                return SimpleNamespace(id=1)

            async def log_out(self):
                state.logged_out_calls += 1
                if state.logout_error is not None:
                    raise state.logout_error
                return True

            async def __call__(self, request):
                key = type(request).__name__
                queue = state.request_errors.get(key)
                if queue:
                    err = queue.pop(0)
                    if err is not None:
                        raise err
                if isinstance(request, FakeGetAllStickersRequest):
                    return SimpleNamespace(sets=list(state.installed))
                if isinstance(request, FakeGetArchivedStickersRequest):
                    sets = list(state.archived_pages.get(request.offset_id, ()))
                    return SimpleNamespace(sets=sets)
                if isinstance(request, FakeSearchStickerSetsRequest):
                    return SimpleNamespace(sets=list(state.search_results))
                if isinstance(request, FakeGetStickerSetRequest):
                    name = request.stickerset.short_name
                    if name not in state.sticker_sets:
                        raise StickersetInvalidError("missing")
                    return state.sticker_sets[name]
                raise AssertionError(f"unexpected request {key}")

            async def iter_download(self, doc):
                state.download_order.append(doc.id)
                state.active_downloads += 1
                state.max_concurrent_downloads = max(
                    state.max_concurrent_downloads, state.active_downloads
                )
                try:
                    if state.download_delay:
                        await asyncio.sleep(state.download_delay)
                    queue = state.download_errors.get(doc.id)
                    if queue:
                        err = queue.pop(0)
                        if err is not None:
                            raise err
                    data = state.payloads[doc.id]
                    if isinstance(data, list):
                        for chunk in data:
                            await asyncio.sleep(0)
                            yield chunk
                    else:
                        mid = max(1, len(data) // 2)
                        yield data[:mid]
                        await asyncio.sleep(0)
                        if data[mid:]:
                            yield data[mid:]
                finally:
                    state.active_downloads -= 1

        return SimpleNamespace(
            TelegramClient=FakeTelegramClient,
            StringSession=FakeStringSession,
            GetAllStickersRequest=FakeGetAllStickersRequest,
            GetArchivedStickersRequest=FakeGetArchivedStickersRequest,
            SearchStickerSetsRequest=FakeSearchStickerSetsRequest,
            GetStickerSetRequest=FakeGetStickerSetRequest,
            InputStickerSetShortName=FakeInputStickerSetShortName,
            DocumentAttributeSticker=FakeDocumentAttributeSticker,
        )


class AccountContext(PluginContext):
    # 模拟宿主 config@1 加密操作语义和 library.import@1 分组提交令牌。
    def __init__(self, workspace, settings=None, *, grouped=True, cancelled=None):
        self.workspace = Path(workspace)
        self.settings = {
            "tdata_path": "",
            "convert_webm": True,
            "output_format": "webp",
            "quality": "standard",
            "bot_token": "",
            "proxy_url": "",
            "api_id": "",
            "api_hash": "",
            "account_session": "",
            "account_pending_auth": "",
            "ffmpeg_path": "",
        }
        self.settings.update(settings or {})
        self.calls = []
        self.events = []
        self.batches = []
        self.statuses = {}
        self.secret_fields = {
            "bot_token",
            "proxy_url",
            "api_hash",
            "account_session",
            "account_pending_auth",
        }
        features = ["library.import@1/import_grouped_batch"] if grouped else []
        super().__init__(
            "account-fixture-task",
            self._dispatch,
            report=self.events.append,
            cancelled=cancelled,
            host={"features": features},
            uses=("library.import@1", "config@1", "resource@1"),
        )

    def _dispatch(self, service, method, arguments, timeout=None):
        self.calls.append((service, method, arguments))
        if service == "config@1" and method == "patch":
            for key, value in arguments["patch"].items():
                if key in self.secret_fields:
                    assert isinstance(value, dict) and "operation" in value
                    op = value["operation"]
                    if op == "set":
                        self.settings[key] = value["value"]
                    elif op == "clear":
                        self.settings[key] = ""
                    elif op == "keep":
                        pass
                    else:
                        raise ValueError("invalid secret op")
                else:
                    self.settings[key] = value
            return {
                key: (
                    {"configured": bool(val)} if key in self.secret_fields else val
                )
                for key, val in self.settings.items()
            }
        if service == "library.import@1" and method == "import_grouped_batch":
            self.batches.append(arguments)
            results = []
            for item in arguments["items"]:
                path = self.workspace / item["path"]
                assert path.is_file()
                assert not Path(item["path"]).is_absolute()
                status = self.statuses.get(
                    (arguments["collection_path"][1], item["client_id"]), "imported"
                )
                row = {"client_id": item["client_id"], "status": status}
                if status != "rejected":
                    row["meme_id"] = int(item["client_id"]) + 100
                results.append(row)
            return {
                "collection_path": arguments["collection_path"],
                "batch_token": arguments.get("batch_token") or "batch-tok-1",
                "collection_token": (
                    arguments.get("collection_token")
                    or f"col-tok-{arguments['collection_path'][1]}"
                ),
                "results": results,
            }
        raise AssertionError(f"unexpected service call: {service}/{method}")


class AccountDescriptorTests(unittest.TestCase):
    def test_descriptor_secrets_actions_and_no_migration_leak(self):
        # 校验描述符注册、受保护密钥、禁止外部写会话和迁移边界。
        descriptor = load_descriptor(ROOT)
        provider = tg.create_plugin()
        registrar = Registrar(descriptor["actions"], descriptor["services"])
        provider.register(registrar)
        registrar.freeze()

        props = descriptor["settings"]["schema"]["properties"]
        for secret in ("api_hash", "account_session", "account_pending_auth"):
            self.assertTrue(props[secret]["x-secret"])
        self.assertNotIn("x-secret", props["api_id"])

        save_props = next(
            a for a in descriptor["actions"] if a["id"] == "save-settings"
        )["input_schema"]["properties"]
        self.assertIn("api_id", save_props)
        self.assertIn("api_hash", save_props)
        self.assertNotIn("account_session", save_props)
        self.assertNotIn("account_pending_auth", save_props)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = AccountContext(tmp)
            for forbidden in ("account_session", "account_pending_auth"):
                with self.assertRaises(ValidationError):
                    registrar.dispatch(
                        "save-settings",
                        ctx,
                        {forbidden: {"operation": "set", "value": "injected"}},
                    )
            with self.assertRaises(ValidationError):
                registrar.dispatch("save-settings", ctx, {"api_hash": "plain"})

        migrated = {
            rule["target"]
            for m in descriptor["migrations"]
            for rule in m.get("rules", [])
        }
        self.assertFalse(
            migrated & {"api_id", "api_hash", "account_session", "account_pending_auth"}
        )

        actions = {a["id"]: a for a in descriptor["actions"]}
        self.assertTrue(
            actions["account-send-code"]["input_schema"]["properties"]["phone"][
                "x-secret"
            ]
        )
        for field in ("code", "password"):
            self.assertTrue(
                actions["account-sign-in"]["input_schema"]["properties"][field][
                    "x-secret"
                ]
            )
        self.assertTrue(actions["account-import-packs"]["background"])
        self.assertIn(
            "library.transaction",
            actions["account-import-packs"]["task"]["resources"],
        )
        contributed = set(descriptor["contributes"][0]["actions"])
        for action_id in (
            "account-status",
            "account-send-code",
            "account-sign-in",
            "account-logout",
            "account-list-packs",
            "account-import-packs",
        ):
            self.assertIn(action_id, contributed)

    def test_account_module_has_no_host_imports(self):
        # 插件源码不得导入宿主 ohmymeme 模块。
        tree = ast.parse((ROOT / "src/ohmymeme_plugin_telegram/account.py").read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith("ohmymeme."))
            elif isinstance(node, ast.Import):
                self.assertFalse(
                    any(alias.name.startswith("ohmymeme.") for alias in node.names)
                )


class AccountProxyAndDependencyTests(unittest.TestCase):
    def test_proxy_parsing_and_missing_dependencies(self):
        self.assertIsNone(account.parse_proxy(""))
        self.assertIsNone(account.parse_proxy(None))
        self.assertEqual(
            account.parse_proxy("http://u%3A1:p%40w@127.0.0.1:8080"),
            {
                "proxy_type": "http",
                "addr": "127.0.0.1",
                "port": 8080,
                "rdns": True,
                "username": "u:1",
                "password": "p@w",
            },
        )
        self.assertEqual(
            account.parse_proxy("socks5://proxy.local:1080"),
            {
                "proxy_type": "socks5",
                "addr": "proxy.local",
                "port": 1080,
                "rdns": False,
                "username": None,
                "password": None,
            },
        )
        self.assertEqual(
            account.parse_proxy("socks5h://proxy.local"),
            {
                "proxy_type": "socks5",
                "addr": "proxy.local",
                "port": 1080,
                "rdns": True,
                "username": None,
                "password": None,
            },
        )
        with self.assertRaises(account.AccountError) as caught:
            account.parse_proxy("https://proxy.local:443")
        self.assertEqual(caught.exception.code, "unsupported_proxy")
        for bad in (
            "ftp://proxy.local:21",
            "socks5://proxy.local:0",
            "http://proxy.local:8080/path",
            "http://proxy.local:8080?x=1",
            "not-a-url",
        ):
            with self.assertRaises(account.AccountError) as err:
                account.parse_proxy(bad)
            self.assertEqual(err.exception.code, "invalid_proxy")

        with tempfile.TemporaryDirectory() as tmp:
            ctx = AccountContext(
                tmp,
                {
                    "api_id": API_ID,
                    "api_hash": API_HASH,
                    "proxy_url": PROXY_URL,
                    "account_session": "saved-session",
                },
            )
            with patch.object(account.importlib.util, "find_spec", return_value=None):
                with self.assertRaises(account.AccountError) as err:
                    account.AccountClient.from_context(ctx)
                self.assertEqual(err.exception.code, "no_socks_proxy")

            ctx.settings["proxy_url"] = ""
            with patch.dict(sys.modules, {"telethon": None}):
                res = account.list_packs(ctx)
                self.assertEqual(res["error_code"], "no_telethon")


class AccountAuthFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = FakeTelethonState()
        self.backend = self.state.backend()
        self.ctx = AccountContext(
            self.root,
            {"api_id": API_ID, "api_hash": API_HASH, "proxy_url": PROXY_URL},
        )
        self.provider = tg.create_plugin()
        descriptor = load_descriptor(ROOT)
        registrar = Registrar(descriptor["actions"], descriptor["services"])
        self.provider.register(registrar)
        self.registrar = registrar.freeze()

    def _assert_no_secrets(self, payload, *extras):
        blob = json.dumps(payload, ensure_ascii=False) + repr(self.ctx.events)
        for secret in (
            API_HASH,
            "proxypass",
            "proxyuser",
            self.state.code_hash,
            self.state.pending_session_value,
            self.state.auth_session_value,
            "password-stage-session-token",
            *extras,
        ):
            self.assertNotIn(secret, blob)

    def test_status_send_code_2fa_and_logout_lifecycle(self):
        phone = "+86 138-0013-8000"
        code = "12345"
        pwd = "my 2fa secret "

        self.assertEqual(
            self.registrar.dispatch("account-status", self.ctx, {}),
            {
                "configured": True,
                "authorized": False,
                "pending_stage": "",
                "error_code": "",
            },
        )

        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            sent = self.registrar.dispatch(
                "account-send-code", self.ctx, {"phone": phone}
            )
            self.assertEqual(
                sent, {"status": "code_sent", "error_code": "", "retry_after": 0}
            )
            self._assert_no_secrets(sent, phone, "+8613800138000")
            self.assertTrue(self.ctx.settings["account_pending_auth"])
            self.assertEqual(self.ctx.settings["account_session"], "")
            self.assertEqual(
                self.state.clients[-1].kwargs["proxy"]["addr"], "127.0.0.1"
            )
            self.assertEqual(
                self.state.clients[-1].kwargs["flood_sleep_threshold"], 0
            )
            self.assertTrue(self.state.clients[-1].disconnected)

            self.assertEqual(
                self.registrar.dispatch("account-status", self.ctx, {})[
                    "pending_stage"
                ],
                "code",
            )

            # 验证码错误保持待验状态，不暴露验证码或手机号。
            self.state.sign_in_errors = [PhoneCodeInvalidError("bad 12345")]
            bad_code = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"code": code}
            )
            self.assertEqual(
                bad_code,
                {
                    "status": "code_required",
                    "error_code": "invalid_code",
                    "retry_after": 0,
                },
            )
            self._assert_no_secrets(bad_code, phone, code)
            self.assertTrue(self.ctx.settings["account_pending_auth"])

            # 验证码通过但触发两步验证，待验状态切换为 password 且移除手机号与 hash。
            self.state.sign_in_errors = [SessionPasswordNeededError("need 2fa")]
            need_2fa = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"code": code}
            )
            self.assertEqual(
                need_2fa,
                {
                    "status": "password_required",
                    "error_code": "",
                    "retry_after": 0,
                },
            )
            self._assert_no_secrets(need_2fa, phone, code)
            pending_doc = json.loads(self.ctx.settings["account_pending_auth"])
            self.assertEqual(pending_doc["stage"], "password")
            self.assertNotIn("phone", pending_doc)
            self.assertNotIn("phone_code_hash", pending_doc)
            self.assertEqual(
                self.registrar.dispatch("account-status", self.ctx, {})[
                    "pending_stage"
                ],
                "password",
            )

            # 两步验证密码错误保持 password 阶段，密码不泄露。
            self.state.sign_in_errors = [PasswordHashInvalidError("bad " + pwd)]
            bad_pwd = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"password": pwd}
            )
            self.assertEqual(
                bad_pwd,
                {
                    "status": "password_required",
                    "error_code": "invalid_password",
                    "retry_after": 0,
                },
            )
            self._assert_no_secrets(bad_pwd, phone, code, pwd)

            # 正确密码完成登录，持久化加密会话并清空待验状态。
            ok = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"password": pwd}
            )
            self.assertEqual(
                ok, {"status": "authorized", "error_code": "", "retry_after": 0}
            )
            self._assert_no_secrets(ok, phone, code, pwd)
            self.assertEqual(
                self.ctx.settings["account_session"], self.state.auth_session_value
            )
            self.assertEqual(self.ctx.settings["account_pending_auth"], "")

            # 退出登录调用远端 log_out 并清空本地会话。
            out = self.registrar.dispatch("account-logout", self.ctx, {})
            self.assertEqual(
                out, {"logged_out": True, "remote_revoked": True, "error_code": ""}
            )
            self.assertEqual(self.state.logged_out_calls, 1)
            self.assertEqual(self.ctx.settings["account_session"], "")
            self.assertEqual(self.ctx.settings["account_pending_auth"], "")

    def test_code_expired_and_credential_change_clear_pending(self):
        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            self.registrar.dispatch(
                "account-send-code", self.ctx, {"phone": "+15551234567"}
            )
            self.state.sign_in_errors = [PhoneCodeExpiredError("expired")]
            res = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"code": "99999"}
            )
            self.assertEqual(res["error_code"], "code_expired")
            self.assertEqual(self.ctx.settings["account_pending_auth"], "")

            self.registrar.dispatch(
                "account-send-code", self.ctx, {"phone": "+15551234567"}
            )
            self.ctx.settings["api_id"] = "999999"
            stale = self.registrar.dispatch(
                "account-sign-in", self.ctx, {"code": "12345"}
            )
            self.assertEqual(stale["error_code"], "auth_expired")
            self.assertEqual(self.ctx.settings["account_pending_auth"], "")

    def test_one_shot_code_and_wrong_password_persists_password_stage(self):
        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            self.registrar.dispatch(
                "account-send-code", self.ctx, {"phone": "+15551234567"}
            )
            self.state.sign_in_errors = [
                SessionPasswordNeededError(),
                PasswordHashInvalidError(),
            ]
            res = self.registrar.dispatch(
                "account-sign-in",
                self.ctx,
                {"code": "12345", "password": "wrong-password"},
            )
            self.assertEqual(
                res,
                {
                    "status": "password_required",
                    "error_code": "invalid_password",
                    "retry_after": 0,
                },
            )
            self._assert_no_secrets(res, "wrong-password")
            pending_doc = json.loads(self.ctx.settings["account_pending_auth"])
            self.assertEqual(pending_doc["stage"], "password")
            self.assertNotIn("phone", pending_doc)

    def test_logout_clears_local_session_even_when_remote_fails(self):
        self.ctx.settings["account_session"] = "saved-session"
        self.ctx.settings["account_pending_auth"] = "stale-pending"
        self.state.logout_error = TimeoutError("proxy down proxypass")
        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            res = self.registrar.dispatch("account-logout", self.ctx, {})
        self.assertEqual(
            res,
            {
                "logged_out": True,
                "remote_revoked": False,
                "error_code": "network_error",
            },
        )
        self._assert_no_secrets(res)
        self.assertEqual(self.ctx.settings["account_session"], "")
        self.assertEqual(self.ctx.settings["account_pending_auth"], "")

    def test_cancel_during_send_code_does_not_persist_or_leak(self):
        flag = {"cancelled": False}
        self.ctx = AccountContext(
            self.root,
            {"api_id": API_ID, "api_hash": API_HASH, "proxy_url": PROXY_URL},
            cancelled=lambda: flag["cancelled"],
        )
        self.state.send_code_delay = 0.5

        async def slow_send(self_client, phone):
            flag["cancelled"] = True
            await asyncio.sleep(0.5)

        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ), patch.object(
            self.backend.TelegramClient, "send_code_request", slow_send
        ):
            with self.assertRaises(TaskCancelled):
                account.send_code(self.ctx, "+8613800138000", backend=self.backend)
        self.assertEqual(self.ctx.settings["account_pending_auth"], "")
        self.assertTrue(self.state.clients[-1].disconnected)


class AccountListAndImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.png_a = make_png((10, 20, 30, 255))
        self.png_b = make_png((40, 50, 60, 255))
        self.state = FakeTelethonState()
        self.backend = self.state.backend()
        # 注意：完全不配置 bot_token，验证账号直连独立于 Bot Token。
        self.ctx = AccountContext(
            self.root,
            {
                "api_id": API_ID,
                "api_hash": API_HASH,
                "proxy_url": PROXY_URL,
                "account_session": "valid-account-session",
                "bot_token": "",
            },
        )
        self.provider = tg.create_plugin()
        descriptor = load_descriptor(ROOT)
        registrar = Registrar(descriptor["actions"], descriptor["services"])
        self.provider.register(registrar)
        self.registrar = registrar.freeze()

    def _set(self, set_id, short_name, title, count=3, *, emojis=False, archived=False):
        return SimpleNamespace(
            id=set_id,
            short_name=short_name,
            title=title,
            count=count,
            emojis=emojis,
            masks=False,
            archived=archived,
        )

    def _pack_response(self, short_name, title, docs, packs=(), *, emojis=False):
        return SimpleNamespace(
            set=self._set(1, short_name, title, len(docs), emojis=emojis),
            documents=docs,
            packs=packs,
        )

    def _doc(self, doc_id, data, mime="image/webp", alt=""):
        self.state.payloads[doc_id] = data
        attrs = [FakeDocumentAttributeSticker(alt)] if alt else []
        return SimpleNamespace(
            id=doc_id,
            dc_id=2,
            size=len(data),
            mime_type=mime,
            attributes=attrs,
        )

    def test_list_installed_archived_pagination_filter_and_search(self):
        self.state.installed = [
            self._set(1, "CatPack", "猫猫日常", 12),
            self._set(2, "CustomEmoji", "表情符号", 20, emojis=True),
        ]
        # 构造跨两页归档与重复短名，检验分页、去重和跳过自定义 Emoji。
        page1 = [
            SimpleNamespace(set=self._set(100 + i, f"Arch_{i}", f"归档{i}", 5, archived=True))
            for i in range(100)
        ]
        page2 = [
            SimpleNamespace(set=self._set(300, "catpack", "重复猫猫", 12, archived=True)),
            SimpleNamespace(set=self._set(301, "DogPack", "修狗合集", 8, archived=True)),
        ]
        self.state.archived_pages = {0: page1, 199: page2}
        self.state.search_results = [
            SimpleNamespace(set=self._set(400, "PublicCat", "公开猫包", 15)),
            SimpleNamespace(set=self._set(401, "EmojiOnly", "自定义", 9, emojis=True)),
        ]
        self.state.sticker_sets["DirectPack"] = self._pack_response(
            "DirectPack", "链接直达包", [self._doc(1, self.png_a)]
        )

        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            installed = self.registrar.dispatch(
                "account-list-packs", self.ctx, {"scope": "installed"}
            )
            self.assertEqual(
                installed["packs"],
                [{"name": "CatPack", "title": "猫猫日常", "count": 12, "archived": False}],
            )

            archived = self.registrar.dispatch(
                "account-list-packs", self.ctx, {"scope": "archived"}
            )
            self.assertEqual(len(archived["packs"]), 102)
            self.assertTrue(all(p["archived"] for p in archived["packs"]))

            filtered = self.registrar.dispatch(
                "account-list-packs", self.ctx, {"scope": "all", "query": "猫"}
            )
            self.assertEqual(
                filtered["packs"],
                [{"name": "CatPack", "title": "猫猫日常", "count": 12, "archived": False}],
            )

            empty_search = self.registrar.dispatch(
                "account-list-packs", self.ctx, {"scope": "search", "query": "  "}
            )
            self.assertEqual(empty_search["error_code"], "invalid_query")

            found = self.registrar.dispatch(
                "account-list-packs",
                self.ctx,
                {"scope": "search", "query": "https://t.me/addstickers/DirectPack"},
            )
            self.assertEqual(
                [p["name"] for p in found["packs"]], ["DirectPack", "PublicCat"]
            )

    def test_session_revoked_clears_stored_session(self):
        self.state.authorized = False
        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            res = self.registrar.dispatch("account-list-packs", self.ctx, {})
        self.assertEqual(res["error_code"], "session_revoked")
        self.assertEqual(self.ctx.settings["account_session"], "")

    def test_account_import_reuses_grouped_tokens_retry_and_no_bot_token(self):
        doc1 = self._doc(11, self.png_a)
        doc2 = self._doc(12, self.png_b, alt="\U0001f431")
        doc3 = self._doc(13, self.png_a)
        self.state.sticker_sets["PackA"] = self._pack_response(
            "PackA",
            "猫猫包",
            [doc1, doc2, doc3],
            packs=[SimpleNamespace(emoticon="\U0001f602", documents=[11])],
        )
        # 第 2 张连续失败 4 次进入失败清单；第 1 张先遇限流后重试成功。
        self.state.download_errors[11] = [FloodWaitError(1)]
        self.state.download_errors[12] = [TimeoutError("drop")] * 4

        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ), patch.object(account.asyncio, "sleep", return_value=None), patch.object(
            online, "BotClient", side_effect=AssertionError("must not use BotClient")
        ):
            first = self.registrar.dispatch(
                "account-import-packs",
                self.ctx,
                {"names": ["PackA"], "include_tags": True},
            )
            self.assertEqual(first["error_code"], "")
            self.assertEqual(first["totals"]["imported"], 2)
            self.assertEqual(first["totals"]["failed"], 1)
            self.assertEqual(
                first["packs"][0]["failures"], [{"index": 2, "code": "network_error"}]
            )
            self.assertEqual(self.ctx.batches[0]["collection_path"][1], "猫猫包")
            self.assertEqual(
                self.ctx.batches[0]["items"][0]["tags"], ["\U0001f602"]
            )
            self.assertEqual(
                [i["position"] for i in self.ctx.batches[0]["items"]], [0, 2]
            )
            self.assertTrue(first["batch"]["batch_token"])
            self.assertEqual(first["retry"]["PackA"]["indices"], [2])

            # 仅重试失败项：只下载第 2 张，沿用原分组令牌、序号与标签选择。
            self.state.download_errors.clear()
            self.state.download_order.clear()
            retried = self.registrar.dispatch(
                "account-import-packs",
                self.ctx,
                {
                    "names": ["PackA"],
                    "retry": first["retry"],
                    "batch": first["batch"],
                    "include_tags": False,
                },
            )
            self.assertEqual(retried["error_code"], "")
            self.assertEqual(retried["retry"], {})
            self.assertEqual(self.state.download_order, [12])
            last_batch = self.ctx.batches[-1]
            self.assertEqual(last_batch["batch_token"], first["batch"]["batch_token"])
            self.assertEqual(
                last_batch["collection_token"], first["batch"]["groups"]["PackA"]
            )
            self.assertEqual(last_batch["items"][0]["position"], 1)
            self.assertEqual(last_batch["items"][0]["tags"], ["\U0001f431"])
            self.assertFalse(list(self.root.iterdir()))

    def test_account_import_requires_grouped_capability_and_skips_default_tags(self):
        no_group_ctx = AccountContext(
            self.root,
            {"api_id": API_ID, "api_hash": API_HASH, "account_session": "tok"},
            grouped=False,
        )
        res = self.registrar.dispatch(
            "account-import-packs", no_group_ctx, {"names": ["PackA"]}
        )
        self.assertEqual(res["error_code"], "grouped_import_unsupported")

        self.state.sticker_sets["PackA"] = self._pack_response(
            "PackA",
            "无标签包",
            [self._doc(21, self.png_a, alt="\U0001f602")],
        )
        with patch.object(account, "_load_telethon", return_value=self.backend), patch.object(
            account, "_ensure_proxy_support"
        ):
            done = self.registrar.dispatch(
                "account-import-packs", self.ctx, {"names": ["PackA"]}
            )
        self.assertEqual(done["error_code"], "")
        self.assertNotIn("tags", self.ctx.batches[0]["items"][0])

    def test_download_ordered_concurrency_limits_and_cancel_cleanup(self):
        docs = [self._doc(30 + i, self.png_a) for i in range(6)]
        self.state.sticker_sets["Many"] = self._pack_response("Many", "并发包", docs)
        self.state.download_delay = 0.02
        flag = {"cancelled": False}
        ctx = AccountContext(
            self.root,
            {
                "api_id": API_ID,
                "api_hash": API_HASH,
                "account_session": "valid-session",
            },
            cancelled=lambda: flag["cancelled"],
        )
        with account.AccountClient.from_context(ctx, backend=self.backend) as client:
            pack = client.get_sticker_set("Many")
            gen = client.download_ordered(pack["stickers"])
            first_sticker, first_path, err = next(gen)
            self.assertEqual(err, "")
            self.assertEqual(first_sticker["file_id"], "30:2")
            (self.root / first_path).unlink()
            # 取消并关闭生成器，验证预取临时文件全部回收。
            flag["cancelled"] = True
            with self.assertRaises(TaskCancelled):
                next(gen)
            gen.close()
        self.assertLessEqual(self.state.max_concurrent_downloads, 4)
        self.assertGreaterEqual(self.state.max_concurrent_downloads, 2)
        self.assertFalse(list(self.root.iterdir()))

    def test_oversized_stream_aborts_and_removes_partial_file(self):
        big_doc = SimpleNamespace(
            id=99, dc_id=2, size=None, mime_type="image/webp", attributes=[]
        )
        self.state.payloads[99] = [b"x" * (10 * 1024 * 1024)] * 3
        self.state.sticker_sets["Huge"] = self._pack_response("Huge", "超大包", [big_doc])
        with account.AccountClient.from_context(self.ctx, backend=self.backend) as client:
            pack = client.get_sticker_set("Huge")
            results = list(client.download_ordered(pack["stickers"]))
        self.assertEqual(results[0][1], "")
        self.assertEqual(results[0][2], "too_large")
        self.assertFalse(list(self.root.iterdir()))

    def test_online_import_packs_default_client_preserved(self):
        # 未传 client 参数时 online.import_packs 仍走原 BotClient 路径。
        with patch.object(online, "BotClient") as mock_bot:
            api = mock_bot.return_value.__enter__.return_value
            api.get_sticker_set.side_effect = online.BotError("invalid_token")
            ctx = AccountContext(self.root, {"bot_token": "1:abc"})
            report = online.import_packs(ctx, ["PackA"], submit=lambda *a: {})
        mock_bot.assert_called_once()
        self.assertEqual(report["packs"][0]["failures"][0]["code"], "invalid_token")


if __name__ == "__main__":
    unittest.main()
