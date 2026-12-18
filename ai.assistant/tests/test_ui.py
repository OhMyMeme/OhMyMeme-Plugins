import re
from pathlib import Path

import pytest
from ohmymeme_plugin_ai_assistant.settings import PRESETS
from ohmymeme_plugin_sdk.ui_policy import validate_ui_html

UI = Path(__file__).resolve().parents[1] / "src/ohmymeme_plugin_ai_assistant/ui"


@pytest.mark.parametrize("page", ["settings", "batch"])
def test_ui(page):
    content = (UI / (page + ".html")).read_bytes()
    assert validate_ui_html(content) == ()
    files = re.findall(r'(?:src|href)="([^"]+)"', content.decode())
    assert files == ["style.css", "theme.js", page + ".js"]
    assert all((UI / name).is_file() for name in files)


def test_presets():
    script = (UI / "settings.js").read_text("utf8")
    for key, (url, model) in PRESETS.items():
        assert f"{key}: ['{url}', '{model}']" in script
