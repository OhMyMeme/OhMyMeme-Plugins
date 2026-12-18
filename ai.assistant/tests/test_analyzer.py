import json

from ohmymeme_plugin_ai_assistant.analyzer import (
    build_messages,
    parse_analysis,
    search_concepts,
    search_score,
)


def test_json_cleanup():
    text = json.dumps(
        dict(
            description=" 猫\x00 ",
            ocr_text="你好",
            tags=[" #Cat ", "cAt", "#", "\x01猫", "a" * 80, "last"],
        )
    )
    result = parse_analysis(text, max_tags=3)
    assert result == dict(
        description="猫 | 图中文字：你好", ocr_text="你好", tags=["Cat", "猫", "a" * 64]
    )
    assert parse_analysis("前文```json\n" + text + "\n```后文", max_tags=3) == result
    assert parse_analysis(text, include_ocr=False)["description"] == "猫"


def test_fallback_and_limit():
    assert parse_analysis(" hello\n") == dict(description="hello", ocr_text="", tags=[])
    assert len(parse_analysis("字" * 4001)["description"]) == 3800
    assert parse_analysis('{"ocr_text":"猫"}')["description"] == "图中文字：猫"
    assert (
        parse_analysis('{"description":"猫咪","ocr_text":"猫"}')["description"]
        == "猫咪"
    )


def test_prompt():
    messages = build_messages(
        dict(language="en", include_ocr=False, custom_prompt="简短"),
        grid=True,
        current_name="secret",
    )
    assert "英文" in messages[0]["content"] and "不提取" in messages[0]["content"]
    assert "2×2" in messages[1]["content"] and "简短" in messages[1]["content"]
    assert "secret" not in str(messages)


def test_model_emoji_tags_remain_exact():
    for arrow in ("\u2934\ufe0f", "\u2935\ufe0f"):
        terms = search_concepts({"tags": [arrow], "description": ""})
        assert search_score(terms, dict(tags=[arrow], description="")) == 1
    analysis = parse_analysis('{"tags":["#️⃣","👩🏽‍💻","!"]}')
    assert analysis["tags"] == ["#️⃣", "👩🏽‍💻", "!"]
    concepts = search_concepts(analysis)
    assert search_score(concepts, dict(tags=["#️⃣"], description="")) > 0
    assert search_score(concepts, dict(tags=["👩🏽‍💻"], description="")) > 0
    assert search_score(concepts, dict(tags=["👩‍💻", "!", "#"], description="")) == 0
    assert (
        search_score(
            search_concepts(parse_analysis('{"tags":["1"]}')),
            dict(tags=["1️⃣"], description=""),
        )
        == 0
    )
