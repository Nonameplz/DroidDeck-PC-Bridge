from pathlib import Path

from ddbg.sync import compute_sync_plan, scan_local_path


def test_sync_plan_upload_skip_and_clean(tmp_path: Path) -> None:
    app_dir = tmp_path / "demo"
    (app_dir / "sub").mkdir(parents=True)
    f_same = app_dir / "same.dll"
    f_mod = app_dir / "sub" / "app.exe"
    f_new = app_dir / "new.txt"
    f_same.write_bytes(b"same-content")
    f_mod.write_bytes(b"new-binary-v2")
    f_new.write_bytes(b"hello")

    scanned = scan_local_path(app_dir)
    by_rel = scanned
    assert set(by_rel) == {"same.dll", "sub/app.exe", "new.txt"}

    remote = {
        "same.dll": {"size": by_rel["same.dll"].size, "sha256": by_rel["same.dll"].sha256},
        "sub/app.exe": {"size": 10, "sha256": "deadbeef"},
        "obsolete.dll": {"size": 4, "sha256": "0000"},
    }

    plan_keep = compute_sync_plan(scanned, remote, clean=False)
    assert {f.rel_path for f in plan_keep.skipped} == {"same.dll"}
    assert {f.rel_path for f in plan_keep.to_upload} == {"sub/app.exe", "new.txt"}
    assert plan_keep.to_delete == []

    plan_clean = compute_sync_plan(scanned, remote, clean=True)
    assert plan_clean.to_delete == ["obsolete.dll"]
