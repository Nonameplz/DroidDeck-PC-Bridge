"""HTTP + SSE client for communicating with the DroidDeck device agent."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Iterator
import urllib.parse

import httpx


class AgentConnectionError(RuntimeError):
    """Raised when the device agent cannot be reached."""


class AgentAPIError(RuntimeError):
    """Raised when the device agent returns a non-2xx HTTP status."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(f"HTTP {status_code} ({code}): {message}")


@dataclass
class SSEEvent:
    event: str
    seq: int
    data: dict[str, object]


class AgentClient:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "AgentClient":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _raise_for_response(self, resp: httpx.Response) -> None:
        if 200 <= resp.status_code < 300:
            return
        code = "http_error"
        message = resp.text.strip() or resp.reason_phrase
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                code = str(payload.get("error") or code)
                message = str(payload.get("message") or message)
        except ValueError:
            pass
        raise AgentAPIError(resp.status_code, code, message)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise AgentConnectionError(f"Cannot reach agent at {self.base_url}: {exc}") from exc
        self._raise_for_response(resp)
        return resp

    def health(self) -> dict[str, object]:
        return self._request("GET", "/api/health").json()

    def info(self) -> dict[str, object]:
        return self._request("GET", "/api/info").json()

    def get_env_snapshot(self) -> dict[str, object]:
        return self._request("GET", "/api/env/snapshot").json()

    def set_env_snapshot(self, env_map: dict[str, str]) -> dict[str, object]:
        return self._request("POST", "/api/env/snapshot", json={"env": env_map}).json()

    def list_apps(self) -> list[dict[str, object]]:
        data = self._request("GET", "/api/apps").json()
        return list(data.get("apps") or [])

    def get_manifest(self, app: str) -> dict[str, dict[str, object]]:
        data = self._request("GET", f"/api/apps/{urllib.parse.quote(app, safe='')}/manifest").json()
        return dict(data.get("files") or {})

    def upload_file(
        self,
        app: str,
        rel_path: str,
        local_path: Path,
        sha256: str | None = None,
    ) -> dict[str, object]:
        size = local_path.stat().st_size
        headers = {"Content-Length": str(size)}
        if sha256:
            headers["X-File-SHA256"] = sha256

        def _file_chunks() -> Iterator[bytes]:
            with local_path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    yield chunk

        encoded_app = urllib.parse.quote(app, safe="")
        resp = self._request(
            "POST",
            f"/api/apps/{encoded_app}/upload",
            params={"path": rel_path},
            headers=headers,
            content=_file_chunks(),
            timeout=httpx.Timeout(300.0, connect=5.0),
        )
        return resp.json()

    def upload_tar_stream(
        self,
        app: str,
        content: Iterator[bytes],
        content_length: int,
        timeout: float = 600.0,
    ) -> dict[str, object]:
        encoded_app = urllib.parse.quote(app, safe="")
        headers = {
            "Content-Type": "application/x-tar",
            "Content-Length": str(content_length),
        }
        resp = self._request(
            "POST",
            f"/api/apps/{encoded_app}/upload-tar",
            headers=headers,
            content=content,
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
        return resp.json()

    def import_staging_tar(
        self,
        app: str,
        staging_file: str,
        cleanup: bool = True,
        timeout: float = 600.0,
    ) -> dict[str, object]:
        encoded_app = urllib.parse.quote(app, safe="")
        resp = self._request(
            "POST",
            f"/api/apps/{encoded_app}/import-tar",
            json={"staging_file": staging_file, "cleanup": cleanup},
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
        return resp.json()

    def delete_files(self, app: str, paths: list[str]) -> list[str]:
        encoded_app = urllib.parse.quote(app, safe="")
        data = self._request(
            "POST",
            f"/api/apps/{encoded_app}/delete-files",
            json={"paths": paths},
        ).json()
        return list(data.get("deleted") or [])

    def delete_app(self, app: str) -> dict[str, object]:
        encoded_app = urllib.parse.quote(app, safe="")
        return self._request("DELETE", f"/api/apps/{encoded_app}").json()

    def start_run(
        self,
        app: str,
        exe: str,
        args: list[str] | None = None,
        proton: str | None = None,
        prefix: str = "default",
        mode: str = "gui",
        verb: str = "wine",
        wrap: str = "direct",
        wrap_args: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "app": app,
            "exe": exe,
            "args": args or [],
            "prefix": prefix,
            "mode": mode,
            "verb": verb,
            "wrap": wrap,
            "wrap_args": wrap_args or [],
            "env": env or {},
        }
        if proton:
            payload["proton"] = proton
        if timeout is not None:
            payload["timeout"] = timeout
        return self._request("POST", "/api/runs", json=payload).json()

    def list_runs(self) -> list[dict[str, object]]:
        data = self._request("GET", "/api/runs").json()
        return list(data.get("runs") or [])

    def get_run(self, run_id: str) -> dict[str, object]:
        return self._request("GET", f"/api/runs/{urllib.parse.quote(run_id, safe='')}").json()

    def get_run_log(self, run_id: str) -> str:
        return self._request("GET", f"/api/runs/{urllib.parse.quote(run_id, safe='')}/log").text

    def kill_run(self, run_id: str) -> dict[str, object]:
        return self._request("POST", f"/api/runs/{urllib.parse.quote(run_id, safe='')}/kill").json()

    def kill_all_runs(self) -> dict[str, object]:
        return self._request("POST", "/api/runs/kill-all").json()

    def stream_run(self, run_id: str, after: int = 0) -> Iterator[SSEEvent]:
        params = {"after": str(after)} if after > 0 else None
        try:
            with self._client.stream(
                "GET",
                f"/api/runs/{urllib.parse.quote(run_id, safe='')}/stream",
                params=params,
                timeout=httpx.Timeout(None, connect=5.0),
            ) as resp:
                if not (200 <= resp.status_code < 300):
                    resp.read()
                    self._raise_for_response(resp)

                event_name = "message"
                event_id = 0
                data_lines: list[str] = []

                for raw_line in resp.iter_lines():
                    line = raw_line.rstrip("\r\n")
                    if line == "":
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            try:
                                parsed = json.loads(raw_data)
                            except ValueError:
                                parsed = {"raw": raw_data}
                            yield SSEEvent(event=event_name, seq=event_id, data=parsed)
                        event_name = "message"
                        event_id = 0
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if ":" in line:
                        field, value = line.split(":", 1)
                        value = value.lstrip(" ")
                    else:
                        field, value = line, ""
                    if field == "event":
                        event_name = value
                    elif field == "id":
                        try:
                            event_id = int(value)
                        except ValueError:
                            event_id = 0
                    elif field == "data":
                        data_lines.append(value)
        except httpx.HTTPError as exc:
            raise AgentConnectionError(f"Lost connection to SSE stream: {exc}") from exc

    def list_prefixes(self) -> list[dict[str, object]]:
        data = self._request("GET", "/api/prefixes").json()
        return list(data.get("prefixes") or [])

    def reset_prefix(self, name: str) -> dict[str, object]:
        return self._request("POST", f"/api/prefixes/{urllib.parse.quote(name, safe='')}/reset").json()

    def delete_prefix(self, name: str) -> dict[str, object]:
        return self._request("DELETE", f"/api/prefixes/{urllib.parse.quote(name, safe='')}").json()

    def list_profiles(self) -> list[dict[str, object]]:
        data = self._request("GET", "/api/profiles").json()
        return list(data.get("profiles") or [])

    def get_profile(self, profile_id: str) -> dict[str, object]:
        return self._request("GET", f"/api/profiles/{urllib.parse.quote(profile_id, safe='')}").json()

    def save_profile(self, payload: dict[str, object]) -> dict[str, object]:
        return self._request("POST", "/api/profiles", json=payload).json()

    def delete_profile(self, profile_id: str) -> dict[str, object]:
        return self._request("DELETE", f"/api/profiles/{urllib.parse.quote(profile_id, safe='')}").json()

    def launch_profile(
        self,
        profile_id: str,
        overrides: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            f"/api/profiles/{urllib.parse.quote(profile_id, safe='')}/launch",
            json=overrides or {},
        ).json()
