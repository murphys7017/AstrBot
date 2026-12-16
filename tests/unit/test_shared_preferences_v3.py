import json

from astrbot.core.db.migration.shared_preferences_v3 import SharedPreferences


def test_shared_preferences_reads_and_writes_utf8(tmp_path):
    path = tmp_path / "shared_preferences.json"
    path.write_text('{"语言": "中文"}', encoding="utf-8")

    preferences = SharedPreferences(path)
    preferences.put("消息", "已保存")

    assert preferences.get("语言") == "中文"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "语言": "中文",
        "消息": "已保存",
    }


def test_shared_preferences_falls_back_to_legacy_system_encoding(
    tmp_path, monkeypatch
):
    path = tmp_path / "shared_preferences.json"
    path.write_bytes('{"label": "café"}'.encode("cp1252"))
    monkeypatch.setattr(
        "astrbot.core.db.migration.shared_preferences_v3.locale.getencoding",
        lambda: "cp1252",
    )

    assert SharedPreferences(path).get("label") == "café"
