import base64
import json
import math
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ohmymeme_plugin_sdk import TaskCancelled

from .settings import (
    check_inference,
    is_local_endpoint,
    validate_base_url,
    validate_proxy_url,
)


class ClientError(ValueError):
    # 只向上层暴露固定错误码。
    def __init__(self, code, status=None):
        self.code = code
        self.status = status
        super().__init__(code)


class _NoAutomaticRedirect(HTTPRedirectHandler):
    # 禁止凭据和图片随重定向转发。
    def redirect_request(self, *args):
        return None


# 同时接受秒数与 HTTP 日期。
def _delay(header, attempt):
    try:
        try:
            seconds = float(header)
        except ValueError:
            seconds = parsedate_to_datetime(header).timestamp() - time.time()
        if math.isfinite(seconds):
            return min(10, max(0, seconds))
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return 2**attempt


# 协作取消，避免长时间睡眠。
def _check(cancelled):
    if cancelled and cancelled():
        raise TaskCancelled("task cancelled")


# 限制读取体积，错误体仅用于识别不支持的参数。
def _request(settings, path, payload=None, cancelled=None):
    url = validate_base_url(settings["base_url"])
    proxy = validate_proxy_url(settings.get("proxy_url", ""))
    proxies = (
        {"http": proxy, "https": proxy} if proxy and not is_local_endpoint(url) else {}
    )
    headers = {"Content-Type": "application/json"}
    if settings.get("api_key"):
        headers["Authorization"] = "Bearer " + settings["api_key"]
    retries = 0
    while True:
        _check(cancelled)
        try:
            opener = build_opener(ProxyHandler(proxies), _NoAutomaticRedirect())
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(url + path, data, headers)
            with opener.open(
                req, timeout=settings.get("timeout_seconds", 45)
            ) as response:
                value = json.loads(response.read(2**21))
            if not isinstance(value, dict):
                raise ClientError("invalid_response")
            return value
        except HTTPError as exc:
            with exc:
                status = exc.code
                if status in (400, 422) and payload and "response_format" in payload:
                    try:
                        body = exc.read(65536).lower()
                    except Exception:
                        body = b""
                    if b"response_format" in body or b"json_object" in body:
                        payload.pop("response_format")
                        continue
                if retries < 2 and (status == 429 or 500 <= status < 600):
                    delay = _delay(exc.headers.get("Retry-After"), retries)
                    retries += 1
                else:
                    code = (
                        "auth_failed" if status in (401, 403, 407) else f"http_{status}"
                    )
                    raise ClientError(code, status) from None
        except (TaskCancelled, ClientError):
            raise
        except Exception:
            raise ClientError("request_failed") from None
        while delay > 0:
            _check(cancelled)
            step = min(delay, 0.1)
            time.sleep(step)
            delay -= step


# 模型目录按名称去重。
def list_models(settings):
    data = _request(settings, "/models").get("data")
    if not isinstance(data, list):
        raise ClientError("invalid_response")
    return sorted(
        {
            row["id"]
            for row in data
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
        }
    )


# 仅在目录接口缺失时触发一次文本探测。
def test_connection(settings):
    start = time.monotonic()
    found = None
    code = ""
    try:
        try:
            found = settings["model"] in list_models(settings)
        except ClientError as exc:
            if exc.status not in (404, 405):
                raise
            reply = _request(
                settings,
                "/chat/completions",
                {
                    "model": settings["model"],
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 1,
                },
            )
            if not reply.get("choices"):
                raise ClientError("invalid_response")
    except ValueError as exc:
        code = str(exc)
    return dict(
        ok=not code,
        error_code=code,
        error="连接失败，请检查地址、凭据和模型。" if code else "",
        latency_ms=round((time.monotonic() - start) * 1000),
        model_found=found,
    )


# 仅将工作区预览编码为多模态消息。
def analyze_image(settings, image_bytes, mime_type, messages, *, cancelled=None):
    check_inference(settings)
    encoded = base64.b64encode(image_bytes).decode("ascii")
    user = messages[-1]
    parts = user["content"]
    if isinstance(parts, str):
        parts = [{"type": "text", "text": parts}]
    image = {
        "type": "image_url",
        "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
    }
    return _complete(
        settings, [*messages[:-1], dict(user, content=[*parts, image])], cancelled
    )


# 文本查询复用相同的隐私门禁、超时及重试策略。
def analyze_query(settings, messages, *, cancelled=None):
    check_inference(settings, text=True)
    return _complete(settings, messages, cancelled)


# 统一解析文本与视觉模型的 JSON 输出。
def _complete(settings, messages, cancelled):
    payload = dict(
        model=settings["model"],
        messages=messages,
        temperature=0.2,
        max_tokens=512,
        response_format={"type": "json_object"},
    )
    reply = _request(settings, "/chat/completions", payload, cancelled)
    try:
        text = reply["choices"][0]["message"]["content"]
        if isinstance(text, list):
            text = "".join(
                p["text"]
                for p in text
                if isinstance(p, dict) and p.get("type") == "text"
            )
        if isinstance(text, str) and text.strip():
            return text
    except (KeyError, IndexError, TypeError):
        pass
    raise ClientError("invalid_response")
