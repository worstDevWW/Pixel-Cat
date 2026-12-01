"""The protected-save marks file, the known folders and the missing installer on macOS."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pixelcat import persistence
from pixelcat.adapters.macos import storage
from pixelcat.updates import buildinfo


def test_everything_stays_in_the_test_home(isolated_dirs: Path) -> None:
    assert storage.marks_file() == isolated_dirs / "home/Library/Application Support/PixelCat-marks.json"
    assert storage.MacKnownFolders().known_folder("videos") == isolated_dirs / "home/Movies"


def test_a_dev_build_has_its_own_marks_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(buildinfo, "_cache", {"channel": "dev"})
    assert storage.marks_file().name == "PixelCat Dev-marks.json"


def test_marks_survive_a_new_run(isolated_dirs: Path) -> None:
    marks = storage.MacSaveMarks()
    assert marks.is_marked("abc") is False                             # no file yet
    marks.mark("abc")
    marks.mark("def")
    marks.mark("abc")
    again = storage.MacSaveMarks()
    assert again.is_marked("abc") and again.is_marked("def") and not again.is_marked("xyz")
    again.forget("abc")
    again.forget("never-marked")
    assert json.loads(storage.marks_file().read_text()) == ["def"]
    assert [p.name for p in storage.marks_file().parent.iterdir()] == ["PixelCat-marks.json"]   # no temp left


def test_the_instance_has_its_own_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    storage.MacSaveMarks().mark("abc")
    monkeypatch.setenv("PIXELCAT_INSTANCE", "-test")
    assert storage.marks_file().name == "PixelCat-marks-test.json"
    assert storage.MacSaveMarks().is_marked("abc") is False


def test_a_damaged_marks_file_raises_and_is_mended(isolated_dirs: Path) -> None:
    path = storage.marks_file()
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    marks = storage.MacSaveMarks()
    with pytest.raises(OSError):
        marks.is_marked("abc")
    marks.mark("abc")
    assert marks.is_marked("abc")


def test_a_failed_write_raises_oserror_and_keeps_the_old_file(monkeypatch: pytest.MonkeyPatch) -> None:
    marks = storage.MacSaveMarks()
    marks.mark("abc")

    def fail(src: str, dst: str) -> None:
        raise PermissionError("read-only")
    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError):
        marks.mark("def")
    assert json.loads(storage.marks_file().read_text()) == ["abc"]
    assert len(list(storage.marks_file().parent.iterdir())) == 1


def test_persistence_uses_the_marks(tmp_path: Path) -> None:
    marks = storage.MacSaveMarks()
    folder = tmp_path / "data"
    folder.mkdir()
    persistence._mark_converted(folder, marks)
    assert persistence._converted(folder, marks)
    persistence.forget_folder(folder, marks)
    assert not persistence._converted(folder, marks)


def test_no_installer_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    assert storage.MacInstaller().run_quiet(None) == 1
    out = capsys.readouterr().out
    assert "no installer on macOS" in out and "drag pixel cat into applications" in out.lower() and "PR 6" not in out


class _Updates:
    """The uninstall callable MacInstaller is given."""

    def __init__(self, ok: bool = True) -> None:
        self.calls: list[bool] = []
        self.ok = ok

    def __call__(self, delete_data: bool):  # type: ignore[no-untyped-def]
        from pixelcat.domain.updates import UninstallResult

        self.calls.append(delete_data)
        return UninstallResult(self.ok, "done")


def _args(**kw: bool):  # type: ignore[no-untyped-def]
    import argparse

    return argparse.Namespace(**{"uninstall": True, "delete_data": False, **kw})


def test_install_only_says_where_the_app_goes(capsys: pytest.CaptureFixture[str]) -> None:
    updates = _Updates()
    inst = storage.MacInstaller(updates)
    assert inst.run_quiet(_args(uninstall=False)) == 1 and inst.run_window("install") == 1
    assert "Applications" in capsys.readouterr().out and updates.calls == []


def test_quiet_uninstall_keeps_the_data_unless_told(capsys: pytest.CaptureFixture[str]) -> None:
    updates = _Updates()
    inst = storage.MacInstaller(updates, lambda: True)
    assert inst.run_quiet(_args()) == 0 and inst.run_quiet(_args(delete_data=True)) == 0
    assert updates.calls == [False, True] and "done" in capsys.readouterr().out
    assert storage.MacInstaller(_Updates(ok=False)).run_quiet(_args()) == 1


def test_uninstall_stops_while_the_cat_runs(capsys: pytest.CaptureFixture[str]) -> None:
    updates = _Updates()
    assert storage.MacInstaller(updates, lambda: False).run_quiet(_args()) == 1
    assert updates.calls == [] and "quit it first" in capsys.readouterr().out
