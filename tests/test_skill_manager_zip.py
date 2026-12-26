from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from astrbot.core.skills.skill_manager import SkillManager


@pytest.mark.parametrize("skill_name_hint", [None, ""])
def test_install_root_zip_rejects_traversal_fallback_without_deleting_data(
    monkeypatch,
    tmp_path: Path,
    skill_name_hint: str | None,
):
    data_dir = tmp_path / "data"
    skills_root = data_dir / "skills"
    existing_skill = skills_root / "existing"
    existing_skill.mkdir(parents=True)
    sentinel = data_dir / "preserve.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    (existing_skill / "SKILL.md").write_text("existing", encoding="utf-8")

    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_data_path",
        lambda: str(data_dir),
    )

    archive_path = tmp_path / "...zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("SKILL.md", "---\ndescription: test\n---\n")

    manager = SkillManager(skills_root=str(skills_root))

    with pytest.raises(ValueError, match="Invalid skill name"):
        manager.install_skill_from_zip(
            str(archive_path), skill_name_hint=skill_name_hint
        )

    assert sentinel.read_text(encoding="utf-8") == "preserve"
    assert (existing_skill / "SKILL.md").read_text(encoding="utf-8") == "existing"


def test_install_multi_skill_zip_activates_all_skills(monkeypatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    skills_root = data_dir / "skills"
    data_dir.mkdir()
    skills_root.mkdir()

    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_data_path",
        lambda: str(data_dir),
    )
    manager = SkillManager(skills_root=str(skills_root))
    first_skill_dir = skills_root / "first"
    first_skill_dir.mkdir()
    (first_skill_dir / "SKILL.md").write_text("old first", encoding="utf-8")

    archive_path = tmp_path / "skills.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("first/SKILL.md", "first skill")
        archive.writestr("second/SKILL.md", "second skill")

    assert manager.install_skill_from_zip(str(archive_path)) == "first, second"
    assert (skills_root / "first" / "SKILL.md").read_text(encoding="utf-8") == (
        "first skill"
    )
    assert (skills_root / "second" / "SKILL.md").read_text(encoding="utf-8") == (
        "second skill"
    )
    config = json.loads(Path(manager.config_path).read_text(encoding="utf-8"))
    assert config["skills"] == {
        "first": {"active": True},
        "second": {"active": True},
    }
    assert not list(skills_root.glob(".skill-stage-*"))


def test_install_multi_skill_zip_rolls_back_on_activation_failure(
    monkeypatch,
    tmp_path: Path,
):
    data_dir = tmp_path / "data"
    skills_root = data_dir / "skills"
    data_dir.mkdir()
    skills_root.mkdir()
    for name in ("first", "second"):
        skill_dir = skills_root / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(f"old {name}", encoding="utf-8")

    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_data_path",
        lambda: str(data_dir),
    )
    manager = SkillManager(skills_root=str(skills_root))
    manager.set_skill_active("first", False)
    manager.set_skill_active("second", False)
    config_before = json.loads(
        Path(manager.config_path).read_text(encoding="utf-8")
    )

    archive_path = tmp_path / "skills.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("first/SKILL.md", "new first")
        archive.writestr("second/SKILL.md", "new second")

    original_set_skill_active = manager.set_skill_active

    def fail_second_activation(name: str, active: bool) -> None:
        if name == "second":
            raise OSError("config write failed")
        original_set_skill_active(name, active)

    monkeypatch.setattr(manager, "set_skill_active", fail_second_activation)
    with pytest.raises(OSError, match="config write failed"):
        manager.install_skill_from_zip(str(archive_path))

    assert (skills_root / "first" / "SKILL.md").read_text(encoding="utf-8") == (
        "old first"
    )
    assert (skills_root / "second" / "SKILL.md").read_text(encoding="utf-8") == (
        "old second"
    )
    assert json.loads(Path(manager.config_path).read_text(encoding="utf-8")) == (
        config_before
    )
    assert not list(skills_root.glob(".skill-stage-*"))
