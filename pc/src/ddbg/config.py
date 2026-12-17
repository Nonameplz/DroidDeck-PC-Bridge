"""Configuration loader and persistence for ddbg."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".ddbg" / "config.json"


@dataclass
class DdbgConfig:
    agent_url: str = "http://127.0.0.1:18080"
    token: str | None = None
    adb_path: str | None = None
    scrcpy_path: str | None = None
    serial: str | None = None
    local_port: int = 18080
    remote_port: int = 18080

    @classmethod
    def load(cls, path: Path = DEFAULT_CONFIG_PATH) -> "DdbgConfig":
        data: dict[str, object] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                pass

        cfg = cls(
            agent_url=str(data.get("agent_url") or cls.agent_url),
            token=str(data["token"]) if data.get("token") else None,
            adb_path=str(data["adb_path"]) if data.get("adb_path") else None,
            scrcpy_path=str(data["scrcpy_path"]) if data.get("scrcpy_path") else None,
            serial=str(data["serial"]) if data.get("serial") else None,
            local_port=int(data.get("local_port") or cls.local_port),
            remote_port=int(data.get("remote_port") or cls.remote_port),
        )

        # Environment variable overrides
        if os.environ.get("DDBG_URL"):
            cfg.agent_url = os.environ["DDBG_URL"]
        if os.environ.get("DDBG_TOKEN"):
            cfg.token = os.environ["DDBG_TOKEN"]
        if os.environ.get("DDBG_ADB"):
            cfg.adb_path = os.environ["DDBG_ADB"]
        if os.environ.get("DDBG_SERIAL"):
            cfg.serial = os.environ["DDBG_SERIAL"]
        return cfg

    def save(self, path: Path = DEFAULT_CONFIG_PATH) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(self), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return path
