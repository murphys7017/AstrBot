from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

from astrbot.core.star.star import StarMetadata
from astrbot.core.star.star_manager import PluginDependencyError, PluginManager


def _metadata(name: str, author: str, version: str, **kwargs) -> StarMetadata:
    return StarMetadata(
        name=name,
        author=author,
        desc="test plugin",
        version=version,
        **kwargs,
    )


def test_plugin_load_plan_orders_provider_before_dependent(tmp_path: Path):
    provider_dir = tmp_path / "provider"
    dependent_dir = tmp_path / "dependent"
    provider_dir.mkdir()
    dependent_dir.mkdir()
    (provider_dir / "metadata.yaml").write_text(
        "name: provider\nauthor: test\ndesc: provider\nversion: '1.5'\n",
        encoding="utf-8",
    )
    (dependent_dir / "metadata.yaml").write_text(
        "name: dependent\nauthor: test\ndesc: dependent\nversion: '1.0'\n"
        "dependencies:\n  test/provider: '>=1,<2'\n",
        encoding="utf-8",
    )
    modules = [
        {"pname": "dependent", "module": "main"},
        {"pname": "provider", "module": "main"},
    ]

    ordered, manifests, errors = PluginManager._plan_plugin_loads(
        modules,
        plugin_store_path=str(tmp_path),
        reserved_plugin_path=str(tmp_path / "reserved"),
    )

    assert [item["pname"] for item in ordered] == ["provider", "dependent"]
    assert manifests["data.plugins.dependent.main"].dependencies == {
        "test/provider": SpecifierSet(">=1,<2")
    }
    assert errors == {}

    targeted, _, targeted_errors = PluginManager._plan_plugin_loads(
        modules,
        plugin_store_path=str(tmp_path),
        reserved_plugin_path=str(tmp_path / "reserved"),
        specified_dir_name="dependent",
    )

    assert [item["pname"] for item in targeted] == ["provider", "dependent"]
    assert targeted_errors == {}


def test_dependency_check_rejects_missing_or_incompatible_provider(monkeypatch):
    provider = _metadata("provider", "test", "2.0")
    dependent = _metadata(
        "dependent",
        "consumer",
        "1.0",
        dependencies={"test/provider": SpecifierSet(">=1,<2")},
    )
    monkeypatch.setattr(
        "astrbot.core.star.star_manager.star_registry",
        [provider],
    )
    provider.initialized = True

    with pytest.raises(PluginDependencyError, match="but '2.0' is loaded"):
        PluginManager._check_plugin_dependencies(dependent)


def test_initialized_dependent_prevents_provider_shutdown(monkeypatch):
    provider = _metadata("provider", "test", "1.5")
    dependent = _metadata(
        "dependent",
        "consumer",
        "1.0",
        dependencies={"test/provider": SpecifierSet(">=1,<2")},
    )
    provider.initialized = True
    dependent.initialized = True
    monkeypatch.setattr(
        "astrbot.core.star.star_manager.star_registry",
        [provider, dependent],
    )

    with pytest.raises(PluginDependencyError, match="disable the dependent"):
        PluginManager._check_plugin_dependents(provider)
