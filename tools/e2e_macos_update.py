#!/usr/bin/env python3
"""Headless end-to-end test of the macOS self-signing and self-update, on this Mac (dev channel only).

    PIXELCAT_MACOS_LIVE=1 .venv/bin/python tools/e2e_macos_update.py [--rebuild] [--delay SECONDS]

Without PIXELCAT_MACOS_LIVE=1 it refuses to run: it launches real apps, signs bundles and uses the keychain tools.

What it does
  1. builds the dev apps 0.0.1, 0.0.2 and 0.0.3 (0.0.3 crashes before its UI) with build_mac.py (reuses
     ``dist/`` builds that are newer than the sources), signs the disk images and the feed with the TEST key
     (tests/fixtures/TEST-ONLY-update-signing-key.pem, the only key a dev build trusts) and serves the feed on
     http://127.0.0.1:<port>/feed.json - one URL, its content is switched per step;
  2. copies 0.0.1 into a scratch install folder (PIXELCAT_DEV_INSTALL_DIR) with ``ditto`` (no quarantine) and starts
     it through ``open -n --env ...`` with QT_QPA_PLATFORM=offscreen: first run = re-sign with the local identity;
  3. publishes 0.0.2: the app finds it, installs it, hands its data key over; publishes 0.0.3: it installs, the new
     version crashes before its UI, the app rolls back and carries on; then the app is stopped.
Every check prints PASS/FAIL; the first failure stops the run.  ``finally`` always cleans up (see ``cleanup``).

Safety: every Keychain access of the launched apps goes to a scratch keychain file (PIXELCAT_TEST_KEYCHAIN); the
app never gets a quarantine flag; nothing under /Applications or the real PixelCat data is touched (the dev
build's own data folder ``PixelCat Dev`` is used and deleted afterwards; the run refuses to start if it exists).
A step that would wait for a password prompt (health phase ``waiting_for_user``) aborts the run.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
WORK = ROOT / "build" / "e2e-macos-update"
HOME = Path.home()
SUPPORT = HOME / "Library" / "Application Support"
DATA = SUPPORT / "PixelCat Dev"
LAUNCH_AGENTS = HOME / "Library" / "LaunchAgents"
LOGIN_KEYCHAIN = f"{HOME}/Library/Keychains/login.keychain-db"
TEST_KEY = ROOT / "tests" / "fixtures" / "TEST-ONLY-update-signing-key.pem"
APP_NAME = "Pixel Cat Dev.app"
BUNDLE_ID = "io.github.worstdevww.pixelcat.dev"
LOCAL_CN = "Pixel Cat Dev Local Signing"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/"
              "Support/lsregister")
SECURITY, CODESIGN, HDIUTIL, XATTR, DITTO, OPEN, PS = ("/usr/bin/security", "/usr/bin/codesign", "/usr/bin/hdiutil",
                                                       "/usr/bin/xattr", "/usr/bin/ditto", "/usr/bin/open", "/bin/ps")
EXE_MARK = "/Contents/MacOS/PixelCatDev"

INSTALL = WORK / "Applications"
APP = INSTALL / APP_NAME
KEYCHAIN = WORK / "test.keychain-db"
SERVE = WORK / "serve"
BACKUP_DIR = DATA / "updates" / "backup"
FAILED_DIR = DATA / "updates" / "failed"
STAGING = DATA / "updates" / "staging.noindex"
HEALTH = DATA / "updates" / "health.json"

VERSIONS = (("0.0.1", False), ("0.0.2", False), ("0.0.3", True))   # (version, crashes before its UI)
used_bundles: set[Path] = {APP, DIST / APP_NAME}
mounts: set[Path] = set()
server: ThreadingHTTPServer | None = None
timings: dict[str, float] = {}


class E2EError(AssertionError):
    pass


def say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(ok: bool, what: str, detail: str = "") -> None:
    say(f"{'PASS' if ok else 'FAIL'}: {what}" + (f" ({detail})" if detail and not ok else ""))
    if not ok:
        raise E2EError(f"{what}: {detail}".rstrip(": "))


def run(argv: list[str | Path], timeout: float = 120, check_rc: bool = False, **kw) -> subprocess.CompletedProcess:
    res = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout, **kw)
    if check_rc and res.returncode != 0:
        raise E2EError(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed: {(res.stderr or res.stdout)[-400:]}")
    return res


def wait_for(cond: Callable[[], bool], timeout: float, what: str, poll: float = 0.5) -> float:
    start = last_seen = time.monotonic()
    while True:
        if cond():
            return time.monotonic() - start
        prompt_guard()
        if app_pids():
            last_seen = time.monotonic()
        elif time.monotonic() - last_seen > 40:
            raise E2EError(f"no app process for 40 s while waiting for: {what}")
        if time.monotonic() - start > timeout:
            raise E2EError(f"timed out after {timeout:.0f} s waiting for: {what}")
        time.sleep(poll)


# ------------------------------------------------------------------ observing the app
def health() -> dict:
    try:
        return json.loads(HEALTH.read_text())
    except (OSError, ValueError):
        return {}


def prompt_guard() -> None:
    if health().get("phase") == "waiting_for_user":
        raise E2EError("a Keychain / password prompt would be needed (health phase waiting_for_user): stopping")


def app_log() -> str:
    parts = []
    for name in ("log.txt.1", "log.txt"):
        with contextlib.suppress(OSError):
            parts.append((DATA / name).read_text(errors="replace"))
    return "\n".join(parts)


def app_pids() -> list[int]:
    out = run([PS, "-axww", "-o", "pid=,command="]).stdout
    pids = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and EXE_MARK in cmd and any(str(p) in cmd for p in (WORK, DATA, DIST)):
            pids.append(int(pid))
    return pids


def info_version(app: Path) -> str | None:
    try:
        return plistlib.loads((app / "Contents" / "Info.plist").read_bytes()).get("CFBundleShortVersionString")
    except (OSError, ValueError):
        return None


def designated(app: Path) -> str:
    res = run([CODESIGN, "-d", "-r-", app])
    return next((ln.split("=>", 1)[1].strip() for ln in (res.stdout + res.stderr).splitlines() if "=>" in ln), "")


def authorities(app: Path) -> list[str]:
    return re.findall(r"^Authority=(.*)$", run([CODESIGN, "-dvv", app]).stderr, re.M)


def local_sha1() -> str:
    return json.loads((DATA / "signing" / "identity.json").read_text())["sha1"].upper()


def leaf(dr: str) -> str | None:
    m = re.search(r'certificate leaf = H"([0-9A-Fa-f]{40})"', dr)
    return m.group(1).upper() if m else None


def has_quarantine(app: Path) -> bool:
    return "com.apple.quarantine" in run([XATTR, "-r", app]).stdout


def sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def backups() -> list[str]:
    return sorted(p.name for p in BACKUP_DIR.iterdir() if p.name != "data") if BACKUP_DIR.is_dir() else []


def lock_is_held() -> bool:
    fh = open(DATA / "instance.lock", "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        fh.close()                      # (closing drops a lock we just got)
    return False


def no_keychain_trouble() -> tuple[bool, str]:
    bad = [ln for ln in app_log().splitlines() if re.search(r"\b(WARNING|ERROR|CRITICAL)\b", ln)
           and re.search(r"keychain|secret|key|unreadable|can't be read|handoff", ln, re.I)
           and "not a Pixel Cat save" not in ln]      # (the damage this test does on purpose to save.dat)
    return not bad, "; ".join(bad[:3])


# ------------------------------------------------------------------ building and serving
def newest_source() -> float:
    files = [ROOT / "main.py", ROOT / "build_mac.py", ROOT / "config.json", *(ROOT / "pixelcat").rglob("*.py")]
    return max(f.stat().st_mtime for f in files if f.is_file())


def dmg_path(version: str) -> Path:
    return DIST / f"PixelCat-Dev-{version}-arm64.dmg"


def ensure_build(version: str, crash: bool, rebuild: bool) -> Path:
    dmg, marker = dmg_path(version), DIST / f".e2e-built-{version}.json"
    fresh = False
    with contextlib.suppress(OSError, ValueError):
        fresh = (not rebuild and dmg.is_file() and dmg.stat().st_mtime > newest_source()
                 and json.loads(marker.read_text()) == {"crash": crash})
    if fresh:
        say(f"reusing {dmg.name}")
        return dmg
    say(f"building {dmg.name}{' (crashes before its UI)' if crash else ''} ...")
    start = time.monotonic()
    argv = [sys.executable, ROOT / "build_mac.py", "--dev", "--version", version]
    if crash:
        argv.append("--test-crash-before-ui")
    res = run(argv, timeout=1800, cwd=ROOT)
    if res.returncode != 0:
        raise E2EError(f"build_mac.py failed: {(res.stderr or res.stdout)[-600:]}")
    marker.write_text(json.dumps({"crash": crash}))
    say(f"built in {time.monotonic() - start:.0f} s")
    return dmg


def sign_file(path: Path) -> None:
    run([sys.executable, ROOT / "tools" / "release" / "sign.py", path, "--key", TEST_KEY], check_rc=True)


def publish(version: str, dmgs: dict[str, Path], port: int) -> None:
    """Make the served feed announce ``version`` (feed.json and its signature switch together)."""
    sys.path.insert(0, str(ROOT / "tools" / "release"))
    from make_feed import build_feed

    dmg = dmgs[version]
    stage = WORK / f"stage-{version}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    feed = json.loads(build_feed(version, dmg, f"Pixel Cat {version} (end-to-end test)"))
    for asset in feed["assets"]:
        asset["url"] = f"http://127.0.0.1:{port}/{dmg.name}"
        asset["sig_url"] = asset["url"] + ".sig"
    (stage / "feed.json").write_text(json.dumps(feed, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    sign_file(stage / "feed.json")
    for name in (dmg.name, dmg.name + ".sig"):
        if not (SERVE / name).exists():
            shutil.copy2(dmg.parent / name, SERVE / name)
    os.replace(stage / "feed.json.sig", SERVE / "feed.json.sig")
    os.replace(stage / "feed.json", SERVE / "feed.json")
    say(f"the feed now announces {version}")


def start_server() -> int:
    global server

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(SERVE), **kw)

        def log_message(self, *args) -> None:       # quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


# ------------------------------------------------------------------ the scratch Keychain
def search_list() -> list[str]:
    out = run([SECURITY, "list-keychains", "-d", "user"]).stdout
    return [ln.strip().strip('"') for ln in out.splitlines() if ln.strip()]


def make_test_keychain() -> None:
    pw = "e2e-" + os.urandom(6).hex()
    script = (f'create-keychain -p "{pw}" "{KEYCHAIN}"\nunlock-keychain -p "{pw}" "{KEYCHAIN}"\n'
              f'set-keychain-settings "{KEYCHAIN}"\n')
    res = run([SECURITY, "-i"], input=script, check_rc=True)
    if re.search(r"returned -?\d+", res.stdout + res.stderr):
        raise E2EError(f"making the test keychain failed: {(res.stdout + res.stderr)[-300:]}")
    if search_list() != [LOGIN_KEYCHAIN]:
        run([SECURITY, "list-keychains", "-d", "user", "-s", LOGIN_KEYCHAIN])
    check(search_list() == [LOGIN_KEYCHAIN], "the search list holds only the login keychain after making the test keychain")


# ------------------------------------------------------------------ launching
def launch_env(port: int, delay: float) -> dict[str, str]:
    return {"PIXELCAT_TEST_KEYCHAIN": str(KEYCHAIN), "PIXELCAT_DEV_INSTALL_DIR": str(INSTALL),
            "PIXELCAT_UPDATE_FEED": f"http://127.0.0.1:{port}/feed.json", "PIXELCAT_NO_PROMPTS": "1",
            "PIXELCAT_E2E_AUTO_INSTALL": "1", "PIXELCAT_UPDATE_CHECK_DELAY": str(delay),
            "QT_QPA_PLATFORM": "offscreen"}


def open_app(env: dict[str, str]) -> None:
    argv: list[str | Path] = [OPEN, "-n"]
    for k, v in env.items():
        argv += ["--env", f"{k}={v}"]
    run([*argv, APP], timeout=60, check_rc=True)


def install_first_copy(dmg: Path) -> None:
    mnt = WORK / "mnt-first"
    mnt.mkdir(parents=True)
    mounts.add(mnt)
    run([HDIUTIL, "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mnt, dmg], timeout=180,
        check_rc=True)
    try:
        src = mnt / APP_NAME
        used_bundles.add(src)
        INSTALL.mkdir(parents=True, exist_ok=True)
        run([DITTO, src, APP], timeout=300, check_rc=True)
        run([LSREGISTER, "-u", src])
    finally:
        run([HDIUTIL, "detach", "-force", mnt], timeout=60)
        mounts.discard(mnt)


# ------------------------------------------------------------------ the test
def refuse_if_dirty() -> None:
    leftovers = [p for p in (DATA, *SUPPORT.glob("PixelCat Dev-marks*.json"), *LAUNCH_AGENTS.glob("*PixelCatDev*"),
                             WORK) if p.exists()]
    if leftovers:
        raise SystemExit(f"refusing to run: {', '.join(map(str, leftovers))} exist(s) already (delete them first)")
    if app_pids():
        raise SystemExit("refusing to run: a Pixel Cat Dev process is running")
    if search_list() != [LOGIN_KEYCHAIN]:
        raise SystemExit(f"refusing to run: the keychain search list is {search_list()}")


def scenario(delay: float, rebuild: bool) -> None:
    WORK.mkdir(parents=True)
    SERVE.mkdir()
    dmgs: dict[str, Path] = {}
    for version, crash in VERSIONS:
        dmgs[version] = ensure_build(version, crash, rebuild)
    for dmg in dmgs.values():
        sign_file(dmg)
    port = start_server()
    publish("0.0.1", dmgs, port)                       # nothing newer yet
    make_test_keychain()
    install_first_copy(dmgs["0.0.1"])
    check(info_version(APP) == "0.0.1" and not has_quarantine(APP), "0.0.1 is in the install folder, no quarantine")
    adhoc_dr = designated(APP)
    check(adhoc_dr.startswith("cdhash"), "0.0.1 as built is ad-hoc signed", adhoc_dr)

    # --- first run: re-sign with the local identity
    say("launching 0.0.1 (first run) ...")
    t0 = time.monotonic()
    open_app(launch_env(port, delay))

    def first_run_done() -> bool:
        return (leaf(designated(APP)) is not None and health().get("phase") == "ui_up"
                and health().get("version") == "0.0.1" and len(app_pids()) == 1)
    wait_for(first_run_done, 300, "the first run to re-sign and come up")
    timings["first run (launch -> re-signed copy up)"] = time.monotonic() - t0
    dr1 = designated(APP)
    check(LOCAL_CN in authorities(APP), f"the installed app is signed by '{LOCAL_CN}'", str(authorities(APP)))
    check(dr1.startswith(f'identifier "{BUNDLE_ID}"') and leaf(dr1) == local_sha1(),
          "its designated requirement is the identifier + the local certificate leaf", dr1)
    check(run([CODESIGN, "--verify", "--deep", "--strict", APP]).returncode == 0, "the signature verifies (strict)")
    check(backups() == ["Pixel Cat Dev.app.bak"], "exactly one backup, without .app", str(backups()))
    check(designated(BACKUP_DIR / backups()[0]).startswith("cdhash"), "the backup is the ad-hoc original")
    check(not has_quarantine(APP), "no quarantine flag on the installed app")
    check(health().get("phase") == "ui_up" and info_version(APP) == "0.0.1", "health: ui_up for 0.0.1")
    check("Pixel Cat started" in app_log(), "the re-signed app started its UI")
    ok, bad = no_keychain_trouble()
    check(ok, "no Keychain trouble in the log", bad)

    # --- update 0.0.1 -> 0.0.2
    pids_before = app_pids()
    say("publishing 0.0.2 ...")
    t0 = time.monotonic()
    publish("0.0.2", dmgs, port)

    def updated(version: str) -> bool:
        return (info_version(APP) == version and health().get("version") == version
                and health().get("phase") == "ui_up" and len(app_pids()) == 1 and app_pids() != pids_before)
    wait_for(lambda: updated("0.0.2"), 420, "the update to 0.0.2")
    timings["update 0.0.1 -> 0.0.2 (feed switched -> new version up)"] = time.monotonic() - t0
    check(True, "the installed version is 0.0.2 and healthy")
    check(len(backups()) == 1 and info_version(BACKUP_DIR / backups()[0]) == "0.0.1"
          and leaf(designated(BACKUP_DIR / backups()[0])) == local_sha1() and not backups()[0].endswith(".app"),
          "exactly one backup: 0.0.1, re-signed, no .app", str(backups()))
    check(designated(APP) == dr1, "the designated requirement is unchanged by the update")
    check(run([CODESIGN, "--verify", "--deep", "--strict", APP]).returncode == 0, "0.0.2's signature verifies")
    log = app_log()
    check("the data key was handed to the new version" in log and "the old version handed over the data key" in log,
          "the key handoff happened (both sides logged it)")
    check("loaded the save: save" in log, "0.0.2 decrypted save.dat with the handed-over key")
    ok, bad = no_keychain_trouble()
    check(ok, "no Keychain trouble in the log", bad)
    check(not (DATA / "updates" / "pending.json").exists(), "the pending-update record is gone")
    check(not any(STAGING.glob("*")) if STAGING.is_dir() else True, "the staging folder is clean")
    kc = run([SECURITY, "find-generic-password", "-s", "PixelCat Dev", "-a", "data-key-v1", KEYCHAIN])
    check(kc.returncode == 0, "the data key lives in the test keychain")
    check(sha(DATA / "save.dat") is not None, "save.dat exists")

    # --- update 0.0.2 -> 0.0.3 (crashes before its UI) -> rollback
    pids_before = app_pids()
    say("publishing 0.0.3 (it crashes before its UI) ...")
    t0 = time.monotonic()
    publish("0.0.3", dmgs, port)
    # the data is copied before the swap: damage save.dat while the new version is being tried; the rollback must
    # put the copy back (it waits at least 1.5 s after the crash before it restores)
    wait_for(lambda: (DATA / "updates" / "pending.json").exists(), 420, "the install of 0.0.3 to start")
    (DATA / "save.dat").write_bytes(b"damaged by the end-to-end test")
    wait_for(lambda: "install result: rolled_back" in app_log(), 420, "the rollback")
    timings["update 0.0.2 -> 0.0.3 -> rollback (feed switched -> rolled back)"] = time.monotonic() - t0
    time.sleep(3)
    check(info_version(APP) == "0.0.2", "the installed version is 0.0.2 again")
    check(designated(APP) == dr1 and run([CODESIGN, "--verify", "--deep", "--strict", APP]).returncode == 0,
          "the restored bundle has the same requirement and verifies")
    check(app_pids() == pids_before, "the running app carried on (same process)", f"{pids_before} -> {app_pids()}")
    check(lock_is_held(), "the single-instance lock is held again")
    check(sorted(p.name for p in FAILED_DIR.iterdir()) == ["Pixel Cat Dev-0.0.3.failed"],
          "the failed 0.0.3 bundle is kept, without .app", str(list(FAILED_DIR.iterdir())))
    failed_json = json.loads((DATA / "updates" / "failed.json").read_text())
    check("0.0.3" in failed_json.get("versions", []), "0.0.3 is remembered as failed")
    restored = sha(DATA / "save.dat")
    check(restored is not None and restored == sha(BACKUP_DIR / "data" / "save.dat")
          and restored != hashlib.sha256(b"damaged by the end-to-end test").hexdigest(),
          "save.dat was damaged during the try and the rollback restored the copy made before the update")
    check(backups() == ["Pixel Cat Dev.app.bak"] and info_version(BACKUP_DIR / backups()[0]) == "0.0.1",
          "0.0.2 is back in place and the one backup is 0.0.1 again (backup.prev restored)", str(backups()))
    ok, bad = no_keychain_trouble()
    check(ok, "no Keychain trouble in the log after the rollback", bad)
    time.sleep(max(2 * delay, 8))
    log = app_log()
    check(log.count("install result: rolled_back") == 1 and "not offering 0.0.3 again" in log,
          "0.0.3 isn't offered again")
    check(app_pids() == pids_before, "the app still runs")
    wait_for(lambda: sha(DATA / "save.dat") != restored, 120, "the next autosave (saves resumed after the rollback)")
    check(True, "the app saves again after the rollback")
    ok, bad = no_keychain_trouble()
    check(ok, "no Keychain trouble after the next autosave", bad)


def stop_app() -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = app_pids()
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
        for _ in range(10):
            if not app_pids():
                return
            time.sleep(0.5)


# ------------------------------------------------------------------ cleaning up
def bundle_paths() -> set[Path]:
    paths = set(used_bundles)
    for folder in (BACKUP_DIR, FAILED_DIR):
        if folder.is_dir():
            paths.update(p for p in folder.iterdir() if p.name != "data")
    if STAGING.is_dir():
        paths.update(STAGING.glob("*/app/*.app"))
    for base in (INSTALL, WORK):
        if base.is_dir():
            paths.update(base.rglob("*.app"))
    return paths


def detach_ours() -> None:
    res = run([HDIUTIL, "info", "-plist"])
    with contextlib.suppress(ValueError, plistlib.InvalidFileException):
        for image in plistlib.loads(res.stdout.encode()).get("images", []):
            image_path = str(image.get("image-path", ""))
            points = [str(e.get("mount-point")) for e in image.get("system-entities", []) if e.get("mount-point")]
            if any(str(p) in image_path for p in (WORK, DATA, DIST)) or any(
                    pt.startswith((str(WORK), str(DATA))) for pt in points):
                for target in points or [image_path]:
                    run([HDIUTIL, "detach", "-force", target], timeout=90)


def cleanup() -> list[str]:
    problems: list[str] = []
    say("cleaning up ...")

    def step(what: str, fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - every step runs
            problems.append(f"{what}: {exc}")

    if server is not None:
        step("stop the feed server", server.shutdown)
    step("stop the app", stop_app)
    step("unregister bundles", lambda: [run([LSREGISTER, "-u", p], timeout=60) for p in sorted(bundle_paths())])
    step("detach images", detach_ours)
    step("delete the signing keychain", lambda: run([SECURITY, "delete-keychain",
                                                     DATA / "signing" / "local-signing.keychain-db"]))
    step("delete the test keychain", lambda: run([SECURITY, "delete-keychain", KEYCHAIN]))
    step("delete the data folder", lambda: shutil.rmtree(DATA, ignore_errors=True))
    for marks in SUPPORT.glob("PixelCat Dev-marks*.json"):
        step("delete the marks", marks.unlink)
    for agent in LAUNCH_AGENTS.glob("*PixelCatDev*"):
        step("delete a LaunchAgent", agent.unlink)
    step("delete the scratch folder", lambda: shutil.rmtree(WORK, ignore_errors=True))
    if search_list() != [LOGIN_KEYCHAIN]:
        problems.append(f"the keychain search list was {search_list()}: restoring it")
        run([SECURITY, "list-keychains", "-d", "user", "-s", LOGIN_KEYCHAIN])
    return problems


def report_cleanup() -> bool:
    ok = True
    lst = run([SECURITY, "list-keychains", "-d", "user"]).stdout.strip()
    print(f"search list: {lst}")
    ok &= search_list() == [LOGIN_KEYCHAIN]
    dump = run([LSREGISTER, "-dump"], timeout=300).stdout
    records = [r for r in re.split(r"\n-{20,}\n", dump) if "pixelcat.dev" in r.lower()]
    print(f"lsregister -dump | grep -c pixelcat.dev: {len(re.findall('pixelcat.dev', dump, re.I))}")
    for r in records:
        print("  still registered:", next((ln.strip() for ln in r.splitlines() if ln.strip().startswith("path:")), "?"))
    ok &= not records
    left = [str(p) for p in (DATA, WORK, *SUPPORT.glob("PixelCat Dev-marks*.json"), *LAUNCH_AGENTS.glob("*PixelCatDev*"))
            if p.exists()]
    print(f"leftover dirs/files: {left or 'none'}")
    ok &= not left
    print(f"processes: {app_pids() or 'none'}")
    ok &= not app_pids()
    item = run([SECURITY, "find-generic-password", "-s", "PixelCat Dev", "-a", "data-key-v1"])
    print(f"Keychain item 'PixelCat Dev' in the login keychain: {'FOUND' if item.returncode == 0 else 'none'}")
    ok &= item.returncode != 0
    return bool(ok)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rebuild", action="store_true", help="build all three apps even if dist/ has fresh ones")
    ap.add_argument("--delay", type=float, default=4.0, help="seconds between the app's update checks (default 4)")
    args = ap.parse_args()
    if os.environ.get("PIXELCAT_MACOS_LIVE") != "1":
        print("refusing to run: set PIXELCAT_MACOS_LIVE=1 (this launches real apps and uses the keychain tools)")
        return 2
    if sys.platform != "darwin":
        print("macOS only")
        return 2
    refuse_if_dirty()
    result = 0
    try:
        scenario(args.delay, args.rebuild)
        say("ALL CHECKS PASSED")
        for name, secs in timings.items():
            say(f"timing: {name}: {secs:.0f} s")
    except BaseException as exc:  # noqa: BLE001 - reported after the cleanup
        say(f"E2E FAILED: {type(exc).__name__}: {exc}")
        for name, secs in timings.items():
            say(f"timing: {name}: {secs:.0f} s")
        if DATA.is_dir():
            tail = app_log().splitlines()[-25:]
            say("last lines of the app's log:\n  " + "\n  ".join(tail))
        result = 1
    finally:
        problems = cleanup()
        if problems:
            say("cleanup problems: " + "; ".join(problems))
            result = 1
        if not report_cleanup():
            say("CLEANUP INCOMPLETE")
            result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
