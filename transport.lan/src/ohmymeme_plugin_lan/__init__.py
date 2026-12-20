import platform
import threading

from ohmymeme_plugin_sdk import TaskCancelled, logged_action

from .server import LanServer

__version__ = "0.1.1"


class Plugin:
    # 工厂和请求均不建立 socket，不复用其他实例的服务状态。
    def __init__(self):
        self._lock = threading.Lock()
        self._server = None

    def register(self, registrar):
        # 所有公开动作均来自 SDK2 描述符。
        registrar.action("inspect", logged_action("LAN 环境检查", self.inspect))
        registrar.action("save-settings", logged_action("LAN 设置", self.save_settings))
        registrar.action("serve", logged_action("LAN 服务", self.serve))

    def inspect(self, context, arguments):
        # 元数据检测不探测网络、DNS 或启动监听。
        context.log("info", "LAN 环境检查开始")
        from .protocol import AESGCM, PROTOCOL_VERSION

        result = {
            "available": AESGCM is not None,
            "hostname": platform.node(),
            "platform": platform.system(),
            "protocol": PROTOCOL_VERSION,
            "version": __version__,
        }
        context.log("info", "LAN 环境检查完成")
        return result

    def save_settings(self, context, arguments):
        # 密钥必须是显式 set/keep/clear，原值不回显给 iframe。
        context.log("info", "开始保存 LAN 设置")
        secret = arguments.get("secret")
        if secret is not None:
            operation = secret.get("operation")
            expected = {"operation", "value"} if operation == "set" else {"operation"}
            if operation not in ("set", "keep", "clear") or set(secret) != expected:
                raise ValueError("invalid secret operation")
        context.call("config@1", "patch", {"patch": arguments})
        context.log("info", "LAN 设置保存完成")
        return {"ok": True}

    def serve(self, context, arguments):
        # 一个动作拥有全部网络与线程，直到主动关闭并排空才交还任务。
        context.log("info", "LAN 服务任务开始")
        context.check_cancelled()
        with self._lock:
            if self._server is not None:
                raise RuntimeError("LAN 服务正在运行")
            server = LanServer(context, __version__)
            self._server = server
        try:
            result = server.serve(arguments.get("allow_secret_config", False))
            context.log("info", "LAN 服务任务完成")
            return result
        except TaskCancelled:
            context.log("info", "LAN 服务任务已取消")
            raise
        except Exception:
            context.log("error", "LAN 服务任务失败")
            raise
        finally:
            with self._lock:
                if self._server is server:
                    self._server = None


def create_plugin():
    # 导入和实例化都不创建原生资源。
    return Plugin()
