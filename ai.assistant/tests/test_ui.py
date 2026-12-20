import re
from pathlib import Path

import pytest
from ohmymeme_plugin_ai_assistant.settings import PRESETS
from ohmymeme_plugin_sdk.ui_policy import validate_ui_html

UI = Path(__file__).resolve().parents[1] / "src/ohmymeme_plugin_ai_assistant/ui"


def test_ui():
    content = (UI / "index.html").read_bytes()
    assert validate_ui_html(content) == ()
    files = re.findall(r'(?:src|href)="([^"]+)"', content.decode())
    assert files == ["style.css", "theme.js", "index.js"]
    assert all((UI / name).is_file() for name in files)
    assert "Generated from ui.openui" in content.decode()
    assert "data-setting=\"provider_preset\"" in content.decode()
    markup = content.decode()
    assert "data-setting=\"batch_limit\"" in markup
    assert markup.index('id="batch-section"') < markup.index('data-setting="batch_limit"')
    script = (UI / "index.js").read_text("utf8")
    assert "data.contribution?.id === 'batch' && data.contribution?.point === 'menu.item'" in script
    assert "batch-section" in script
    assert 'data-secret-action="api_key"' in content.decode()
    assert 'data-operation="set"' in content.decode()
    assert 'data-operation="clear"' in content.decode()
    assert 'function secretOperation(key)' in script
    assert "function setTaskStatus(message)" in script
    assert "el('status').textContent = message" in script


def test_presets():
    script = (UI / "index.js").read_text("utf8")
    for key, (url, model) in PRESETS.items():
        assert f"{key}: ['{url}', '{model}']" in script
