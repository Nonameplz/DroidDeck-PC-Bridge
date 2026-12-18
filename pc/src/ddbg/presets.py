"""Built-in Proton / Wine / DXVK debugging environment presets."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DebugPreset:
    name: str
    label: str
    description: str
    env: dict[str, str]

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "env": dict(self.env),
        }


BUILTIN_PRESETS: tuple[DebugPreset, ...] = (
    DebugPreset(
        name="standard",
        label="Standard",
        description="默认纯净环境，不额外注入调试变量。",
        env={},
    ),
    DebugPreset(
        name="wine-debug",
        label="Wine Debug",
        description="开启 Proton 日志并记录 Wine 错误与 DLL 加载明细（PROTON_LOG=1, WINEDEBUG=+err,+loaddll）。",
        env={
            "PROTON_LOG": "1",
            "WINEDEBUG": "+err,+loaddll",
        },
    ),
    DebugPreset(
        name="dxvk-debug",
        label="DXVK Debug",
        description="显示完整 DXVK HUD 并将 DXVK 日志级别调至 info。",
        env={
            "DXVK_HUD": "full",
            "DXVK_LOG_LEVEL": "info",
        },
    ),
    DebugPreset(
        name="wined3d-fallback",
        label="WineD3D Fallback",
        description="绕过 DXVK，回退至 WineD3D（OpenGL）用于对比排查 Vulkan/Turnip 问题。",
        env={
            "PROTON_USE_WINED3D": "1",
        },
    ),
    DebugPreset(
        name="no-esync-fsync",
        label="No Esync/Fsync",
        description="禁用 esync 与 fsync，用于排查多线程同步或锁死问题。",
        env={
            "PROTON_NO_ESYNC": "1",
            "PROTON_NO_FSYNC": "1",
        },
    ),
)

_PRESET_MAP: dict[str, DebugPreset] = {p.name: p for p in BUILTIN_PRESETS}


def list_presets() -> list[DebugPreset]:
    return list(BUILTIN_PRESETS)


def get_preset(name: str) -> DebugPreset:
    key = name.strip().lower()
    preset = _PRESET_MAP.get(key)
    if preset is None:
        valid = ", ".join(p.name for p in BUILTIN_PRESETS)
        raise ValueError(f"Unknown preset {name!r}. Available presets: {valid}")
    return preset


def resolve_preset_env(
    preset_names: list[str] | tuple[str, ...] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Merge selected presets in order, then apply explicit environment overrides."""
    merged: dict[str, str] = {}
    for raw_name in preset_names or ():
        preset = get_preset(raw_name)
        merged.update(preset.env)
    if overrides:
        merged.update(overrides)
    return merged
