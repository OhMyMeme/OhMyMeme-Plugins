import re
from urllib.parse import urlsplit

PRESETS = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "qwen": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-vl-plus"),
    "ollama": ("http://127.0.0.1:11434/v1", "llava"),
    "lmstudio": ("http://127.0.0.1:1234/v1", "llava"),
}


# 在 urlsplit 剥离换行前校验原文，拒绝含糊的主机与端口。
def _validate(url, proxy=False):
    try:
        if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f-\x9f\\?#]", url):
            raise ValueError
        parts = urlsplit(url)
        if (
            parts.scheme not in (("http",) if proxy else ("http", "https"))
            or not parts.hostname
            or parts.port == 0
        ):
            raise ValueError
        host = parts.netloc.rsplit("@", 1)[-1]
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:]+\]|[\w.-]+)(?::[0-9]+)?", host):
            raise ValueError
        if (
            proxy
            and parts.path not in ("", "/")
            or not proxy
            and parts.username is not None
        ):
            raise ValueError
        return url.rstrip("/")
    except ValueError:
        raise ValueError("invalid_proxy_url" if proxy else "invalid_base_url") from None


# 端点仅允许无凭据的 HTTP(S) 地址。
def validate_base_url(url):
    return _validate(url)


# urllib 不支持到代理的 TLS 隧道，空值表示直连。
def validate_proxy_url(url):
    return "" if url == "" else _validate(url, True)


# 只信任明确列出的回环地址。
def is_local_endpoint(url):
    return urlsplit(validate_base_url(url)).hostname in (
        "localhost",
        "127.0.0.1",
        "::1",
    )


# 在构造请求体前按数据类型独立复核外发授权。
def check_inference(settings, *, text=False):
    local = is_local_endpoint(settings.get("base_url", ""))
    proxy = validate_proxy_url(settings.get("proxy_url", ""))
    if not settings.get("model", "").strip():
        raise ValueError("invalid_model")
    if text:
        if (not local or proxy) and settings.get(
            "text_privacy_acknowledged"
        ) is not True:
            raise ValueError("text_confirmation_required")
    elif not local and settings.get("privacy_acknowledged") is not True:
        raise ValueError("privacy_confirmation_required")
