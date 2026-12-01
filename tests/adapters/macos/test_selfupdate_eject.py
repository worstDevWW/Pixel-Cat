"""Ejecting the dmg the app was installed from (fake hdiutil, fake LaunchServices)."""
from __future__ import annotations

import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.macos.fakes import FakeRun
from adapters.macos.sufakes import make_bundle
from pixelcat.adapters.macos import _objc
from pixelcat.adapters.macos.selfupdate import MacSelfUpdate, bundle, eject
from pixelcat.adapters.macos.selfupdate.layout import Context, Layout

ID = "io.test.pixelcat"


class World:
    def __init__(self, tmp: Path, run: FakeRun, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp, self.run = tmp, run
        self.apps = tmp / "Applications"
        self.running = make_bundle(self.apps / "Pixel Cat.app", "1.0", ID)
        self.ctx = Context(Layout(tmp / "data"), self.running, ID, "1.0", True)
        self.mounts: list[Path] = []
        self.registered: list[Path] = []
        self.hdiutil_info()
        run.answer([bundle.HDIUTIL, "detach"])
        run.answer([bundle.LSREGISTER, "-u"])
        urls = lambda _id: [SimpleNamespace(path=lambda p=p: str(p)) for p in self.registered]   # noqa: E731
        workspace = SimpleNamespace(URLsForApplicationsWithBundleIdentifier_=urls)
        monkeypatch.setattr(_objc, "AK", SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace)))

    def hdiutil_info(self, stdout: str | None = None, returncode: int = 0) -> None:
        if stdout is None:
            stdout = plistlib.dumps({"images": [
                {"system-entities": [{"dev-entry": "/dev/disk4"}, {"mount-point": str(m)}]} for m in self.mounts]}).decode()
        self.run._answers = [a for a in self.run._answers if a[0] != (bundle.HDIUTIL, "info", "-plist")]
        self.run.answer([bundle.HDIUTIL, "info", "-plist"], stdout=stdout, returncode=returncode)

    def image(self, name: str, bundle_id: str | None = ID, under: Path | None = None) -> Path:
        mount = (under or self.tmp / "Volumes") / name
        mount.mkdir(parents=True)
        if bundle_id:
            make_bundle(mount / "Pixel Cat.app", "1.0", bundle_id)
        self.mounts.append(mount)
        self.hdiutil_info()
        return mount

    def argvs(self, tool: str, verb: str) -> list[str]:
        return [c[-1] for c in self.run.calls if c[0] == tool and c[1] == verb]


@pytest.fixture
def w(tmp_path: Path, fake_run: FakeRun, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, fake_run, monkeypatch)


def test_an_image_with_our_app_is_unregistered_and_detached(w: World) -> None:
    mount = w.image("Pixel Cat")
    eject.eject_install_images(w.ctx)
    assert w.argvs(bundle.HDIUTIL, "detach") == [str(mount)] and "-force" not in w.run.calls[-1]
    assert w.argvs(bundle.LSREGISTER, "-u") == [str(mount / "Pixel Cat.app")]


def test_other_images_our_staging_and_the_image_holding_the_running_bundle_stay(w: World) -> None:
    w.image("Other", "io.other.app")
    w.image("Empty", None)
    w.image("staging", under=w.ctx.layout.staging)
    inside = w.image("Mine")
    w.ctx = Context(w.ctx.layout, inside / "Pixel Cat.app", ID, "1.0", True)
    eject.eject_install_images(w.ctx)
    assert w.argvs(bundle.HDIUTIL, "detach") == [] and w.argvs(bundle.LSREGISTER, "-u") == []


def test_a_busy_image_is_left_mounted_and_the_rest_still_goes(w: World, caplog: pytest.LogCaptureFixture) -> None:
    busy, other = w.image("Busy"), w.image("Pixel Cat 2")
    w.run.answer([bundle.HDIUTIL, "detach", str(busy)], returncode=16, stderr="hdiutil: couldn't unmount: Resource busy")
    with caplog.at_level("INFO"):
        eject.eject_install_images(w.ctx)
    assert w.argvs(bundle.HDIUTIL, "detach") == [str(busy), str(other)]
    assert "left the disk image" in caplog.text and "ejected the disk image" in caplog.text


def test_stale_records_under_volumes_are_forgotten_but_live_ones_stay(w: World) -> None:
    w.registered = [Path("/Volumes/Gone-xyz/Pixel Cat.app"), w.running, Path("/Applications")]
    eject.eject_install_images(w.ctx)
    assert w.argvs(bundle.LSREGISTER, "-u") == ["/Volumes/Gone-xyz/Pixel Cat.app"]


def test_errors_never_escape(w: World) -> None:
    w.hdiutil_info("", returncode=1)
    eject.eject_install_images(w.ctx)
    w.hdiutil_info("not a plist")
    eject.eject_install_images(w.ctx)


@pytest.mark.parametrize("installed, source", [(True, False), (False, False), (True, True)])
def test_started_ejects_only_for_the_supported_app_in_its_install_location(
        w: World, monkeypatch: pytest.MonkeyPatch, installed: bool, source: bool) -> None:
    jobs: list = []
    monkeypatch.setattr(bundle, "in_install_location", lambda p, dev: installed)
    ctx = Context(w.ctx.layout, None, "", "1.0", True) if source else w.ctx
    su = MacSelfUpdate(object(), ctx=ctx, background=jobs.append)
    monkeypatch.setattr(MacSelfUpdate, "_parts_", lambda self: (_ for _ in ()).throw(RuntimeError("no parts")))
    su.started()
    assert len(jobs) == (1 if installed and not source else 0) and w.run.calls == []
    if jobs:
        w.image("Pixel Cat")
        jobs[0]()
        assert len(w.argvs(bundle.HDIUTIL, "detach")) == 1
