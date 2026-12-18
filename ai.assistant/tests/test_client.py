import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from ohmymeme_plugin_ai_assistant import client
from ohmymeme_plugin_ai_assistant.settings import (
    is_local_endpoint,
    validate_base_url,
    validate_proxy_url,
)
from ohmymeme_plugin_sdk import TaskCancelled


@pytest.fixture
def server():
    received = []
    replies = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            size = int(self.headers.get("Content-Length", "0"))
            received.append(
                (
                    self.path,
                    self.headers.get(
                        "Proxy-Authorization"
                        if self.path.startswith("http://")
                        else "Authorization"
                    ),
                    json.loads(self.rfile.read(size)) if size else None,
                )
            )
            status, body, headers = replies.pop(0) if replies else (500, {}, {})
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield dict(
                base_url=f"http://127.0.0.1:{http.server_port}/v1/",
                model="vision",
                api_key="secret-key",
            ), replies, received
        finally:
            http.shutdown()
            thread.join()


def infer(settings, cancelled=None):
    return client.analyze_image(
        settings,
        b"abc",
        "image/jpeg",
        [dict(role="user", content="prompt")],
        cancelled=cancelled,
    )


def test_http_proxy(server, monkeypatch):
    settings, replies, received = server
    proxy = settings["base_url"].removesuffix("v1/").replace("//", "//user:private@")
    settings.update(base_url="http://models.invalid/v1", proxy_url=proxy)
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    replies.extend([(200, {"data": [{"id": "vision"}]}, {}), (407, "private", {})])
    assert client.list_models(settings) == ["vision"]
    assert received[0][0] == "http://models.invalid/v1/models"
    assert received[0][1] == "Basic " + base64.b64encode(b"user:private").decode()
    result = client.test_connection(settings)
    assert result["error_code"] == "auth_failed"
    assert "private" not in str(result) and "secret-key" not in str(result)
    settings["proxy_url"] = proxy.replace("http://", "https://")
    assert client.test_connection(settings)["error_code"] == "invalid_proxy_url"
    assert len(received) == 2


def test_multimodal_fallback(server):
    settings, replies, received = server
    replies.extend(
        [
            (422, "unsupported response_format", {}),
            (
                200,
                {"choices": [{"message": {"content": [dict(type="text", text="ok")]}}]},
                {},
            ),
        ]
    )
    assert infer(settings) == "ok"
    path, auth, body = received[0]
    assert path == "/v1/chat/completions" and auth == "Bearer secret-key"
    assert (
        body["messages"][0]["content"][1]["image_url"]["url"]
        == "data:image/jpeg;base64,YWJj"
    )
    assert body["response_format"] == {"type": "json_object"}
    assert "response_format" not in received[1][2]


def test_redirect_and_auth(server):
    settings, replies, received = server
    settings["proxy_url"] = "http://user:private@localhost:8080"
    replies.extend(
        [(302, {}, {"Location": "/leak"}), (401, "secret-key private YWJj", {})]
    )
    with pytest.raises(client.ClientError, match="http_302"):
        infer(settings)
    assert len(received) == 1
    with pytest.raises(client.ClientError) as error:
        infer(settings)
    assert str(error.value) == "auth_failed"
    assert not any(path == "/leak" for path, _, _ in received)


def test_retry_and_cancel(server, monkeypatch):
    settings, replies, received = server
    waits = []
    monkeypatch.setattr(client.time, "sleep", waits.append)
    replies.extend(
        [
            (429, {}, {"Retry-After": "60"}),
            (502, {}, {}),
            (200, {"choices": [{"message": {"content": "done"}}]}, {}),
        ]
    )
    assert infer(settings) == "done"
    assert sum(waits) == pytest.approx(12) and max(waits) <= 0.1
    waits.clear()
    replies.append((429, {}, {}))
    with pytest.raises(TaskCancelled):
        infer(settings, lambda: bool(waits))
    assert len(received) == 4 and waits == [0.1]


def test_models_and_connection(server):
    settings, replies, received = server
    replies.extend(
        [(200, dict(data=[dict(id=k) for k in ["vision", "a", "vision"]]), {})] * 2
    )
    assert client.list_models(settings) == ["a", "vision"]
    assert client.test_connection(settings)["model_found"] is True
    replies.extend([(404, {}, {}), (200, dict(choices=[{}]), {})])
    result = client.test_connection(settings)
    assert result["ok"] and result["model_found"] is None
    assert received[-1][2]["max_tokens"] == 1


@pytest.mark.parametrize(
    "url",
    [
        "ftp://host",
        "https://user:x@host",
        "http://host?x",
        "http://host#",
        "http://host\n",
        "http://host:99999",
        "http://[::1]evil",
    ],
)
def test_invalid_base(url):
    with pytest.raises(ValueError, match="invalid_base_url"):
        validate_base_url(url)


def test_privacy():
    assert all(
        is_local_endpoint("http://" + x) for x in ["localhost", "127.0.0.1", "[::1]:80"]
    )
    assert not is_local_endpoint("https://localhost.example")
    with pytest.raises(ValueError, match="invalid_proxy_url"):
        validate_proxy_url("https://proxy\r")
    with pytest.raises(ValueError, match="privacy_confirmation_required"):
        infer(dict(base_url="https://example.org", model="x"))


def test_text_query_request(monkeypatch):
    requests = []

    def request(settings, path, payload, cancelled):
        requests.append((path, payload))
        return {"choices": [{"message": {"content": '{"tags":["困猫"]}'}}]}

    monkeypatch.setattr(client, "_request", request)
    settings = dict(base_url="https://example.org/v1", model="vision")
    messages = [dict(role="user", content="想睡觉了")]
    settings["privacy_acknowledged"] = True
    with pytest.raises(ValueError, match="text_confirmation_required"):
        client.analyze_query(settings, messages)
    assert not requests
    settings.update(privacy_acknowledged=False, text_privacy_acknowledged=True)
    assert client.analyze_query(settings, messages) == '{"tags":["困猫"]}'
    assert requests[0][0] == "/chat/completions"
    assert requests[0][1]["messages"] == messages
    assert requests[0][1]["max_tokens"] == 512
    settings.update(
        base_url="http://localhost:11434/v1",
        proxy_url="http://proxy.invalid",
        text_privacy_acknowledged=False,
    )
    with pytest.raises(ValueError, match="text_confirmation_required"):
        client.analyze_query(settings, messages)
    settings["proxy_url"] = ""
    assert client.analyze_query(settings, messages) == '{"tags":["困猫"]}'
    settings["model"] = ""
    with pytest.raises(ValueError, match="invalid_model"):
        client.analyze_query(settings, messages)
