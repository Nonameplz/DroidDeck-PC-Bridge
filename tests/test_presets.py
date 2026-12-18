import pytest

from ddbg.presets import get_preset, list_presets, resolve_preset_env


def test_builtin_presets_exist() -> None:
    names = {p.name for p in list_presets()}
    assert {
        "standard",
        "wine-debug",
        "dxvk-debug",
        "wined3d-fallback",
        "no-esync-fsync",
    } <= names


def test_resolve_preset_env_merge_and_override() -> None:
    merged = resolve_preset_env(
        ["wine-debug", "dxvk-debug"],
        overrides={"WINEDEBUG": "+err,+seh", "CUSTOM": "1"},
    )
    assert merged["PROTON_LOG"] == "1"
    assert merged["WINEDEBUG"] == "+err,+seh"
    assert merged["DXVK_HUD"] == "full"
    assert merged["DXVK_LOG_LEVEL"] == "info"
    assert merged["CUSTOM"] == "1"


def test_unknown_preset_raises() -> None:
    assert get_preset("standard").env == {}
    with pytest.raises(ValueError, match="Unknown preset"):
        get_preset("does-not-exist")
