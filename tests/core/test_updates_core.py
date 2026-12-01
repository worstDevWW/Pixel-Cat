"""Self-update, core part: signature, signed feed and download, failed versions, build info."""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

from fakes.updates import (DMG_URL, FEED_URL, FakeNet, FakeResponse, feed_doc, other_key, pub_b64, sign, throwaway_key)
from pixelcat import paths
from pixelcat.updates import buildinfo, failed, feed, keys, signature
from pixelcat.updates.feed import UpdateError
from pixelcat.updates.signature import SignatureError

PUB = pub_b64(throwaway_key())
DMG = b"pretend this is a disk image" * 100


# ---------------------------------------------------------------- the test key
def test_the_throwaway_key_matches_its_public_half() -> None:
    assert keys.TEST_PUBLIC_KEY == PUB
    assert "never use" in (Path(__file__).parents[1] / "fixtures" / "TEST-ONLY-update-signing-key.pem").read_text()


# ---------------------------------------------------------------- signature
def test_a_good_signature_passes_raw_or_base64(tmp_path: Path) -> None:
    sig = sign(b"data")
    signature.verify_bytes(PUB, b"data", sig)
    signature.verify_bytes(PUB, b"data", base64.b64encode(sig) + b"\n")
    (tmp_path / "f").write_bytes(b"data")
    signature.verify_file(PUB, tmp_path / "f", sig)


@pytest.mark.parametrize("data, sig", [(b"datA", None), (b"data", b"short"), (b"data", b"!" * 64),
                                       (b"data", base64.b64encode(b"x" * 63)), (b"data", b"")])
def test_a_bad_signature_is_refused(data: bytes, sig: bytes | None) -> None:
    with pytest.raises(SignatureError):
        signature.verify_bytes(PUB, data, sign(b"data") if sig is None else sig)


def test_a_wrong_key_is_refused() -> None:
    with pytest.raises(SignatureError):
        signature.verify_bytes(PUB, b"data", sign(b"data", other_key()))
    with pytest.raises(SignatureError):
        signature.verify_bytes(pub_b64(other_key()), b"data", sign(b"data"))


@pytest.mark.parametrize("pub", [None, "", "not base64!", base64.b64encode(b"short").decode()])
def test_no_or_broken_public_key_refuses_everything(pub: str | None) -> None:
    with pytest.raises(SignatureError):
        signature.verify_bytes(pub, b"data", sign(b"data"))


def test_a_changed_file_or_a_missing_one_is_refused(tmp_path: Path) -> None:
    sig = sign(b"data")
    (tmp_path / "f").write_bytes(b"dat")
    with pytest.raises(SignatureError):
        signature.verify_file(PUB, tmp_path / "f", sig)
    with pytest.raises(SignatureError):
        signature.verify_file(PUB, tmp_path / "nope", sig)


def test_each_channel_trusts_one_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "RELEASE_PUBLIC_KEY", "RELEASE")
    monkeypatch.setattr(keys, "TEST_PUBLIC_KEY", "TEST")
    assert keys.key_for_channel("release") == "RELEASE"
    assert keys.key_for_channel("dev") == "TEST"
    assert keys.key_for_channel(None) is None
    monkeypatch.setattr(keys, "RELEASE_PUBLIC_KEY", None)
    assert keys.key_for_channel("release") is None          # no release key yet: updater off


def test_the_release_key_is_not_the_test_key() -> None:
    assert keys.RELEASE_PUBLIC_KEY != keys.TEST_PUBLIC_KEY


# ---------------------------------------------------------------- build info
def test_source_runs_have_no_channel() -> None:
    assert (buildinfo.channel(), buildinfo.app_suffix(), buildinfo.is_dev()) == (None, "", False)


def test_build_info_is_read_from_the_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "build_info.json").write_text(json.dumps(
        {"channel": "dev", "bundle_id": "x.dev", "feed_url": "https://f.example/feed.json"}))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(buildinfo, "_cache", None)
    assert (buildinfo.channel(), buildinfo.app_suffix(), buildinfo.bundle_id(), buildinfo.feed_url()) == \
        ("dev", " Dev", "x.dev", "https://f.example/feed.json")


@pytest.mark.parametrize(("info", "crashes"), [({"channel": "dev", "test_crash_before_ui": True}, True),
                                               ({"channel": "dev"}, False),
                                               ({"channel": "release", "test_crash_before_ui": True}, False)])
def test_the_crash_test_hook_is_for_the_dev_channel_only(monkeypatch: pytest.MonkeyPatch, info: dict, crashes: bool) -> None:
    monkeypatch.setattr(buildinfo, "_cache", info)
    assert buildinfo.test_crash_before_ui() is crashes


@pytest.mark.parametrize("content", ["", "{", "[]", json.dumps({"channel": "beta"})])
def test_broken_build_info_means_a_plain_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    (tmp_path / "build_info.json").write_text(content)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(buildinfo, "_cache", None)
    assert buildinfo.channel() is None


# ---------------------------------------------------------------- feed url
def test_feed_url_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(feed.FEED_ENV, raising=False)
    assert feed.feed_url() == feed.DEFAULT_FEED_URL
    monkeypatch.setattr(buildinfo, "_cache", {"channel": "release", "feed_url": "https://build.example/feed.json"})
    assert feed.feed_url() == "https://build.example/feed.json"
    assert feed.feed_url("https://config.example/feed.json") == "https://config.example/feed.json"
    monkeypatch.setenv(feed.FEED_ENV, "http://localhost:9/feed.json")
    assert feed.feed_url("https://config.example/feed.json") == "http://localhost:9/feed.json"


# ---------------------------------------------------------------- fetching the signed feed
def net_with(dmg: bytes = DMG, **kw) -> FakeNet:  # type: ignore[no-untyped-def]
    net = FakeNet()
    net.publish(dmg, **kw)
    return net


def test_a_signed_feed_is_returned() -> None:
    rel = feed.fetch_release(FEED_URL, PUB, get=net_with())
    assert rel.version == "2.0" and rel.asset_for("arm64") is not None


def test_the_signature_is_checked_before_the_feed_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    net = net_with()
    net.serve(FEED_URL, net.files[FEED_URL].replace(b"Better", b"Evil  "))      # tampered after signing
    seen: list[bytes] = []
    monkeypatch.setattr(feed, "parse_feed", lambda data, **k: seen.append(data))
    with pytest.raises(UpdateError, match="isn't signed"):
        feed.fetch_release(FEED_URL, PUB, get=net)
    assert seen == []


def test_a_feed_signed_with_another_key_or_without_a_key_is_refused() -> None:
    with pytest.raises(UpdateError):
        feed.fetch_release(FEED_URL, PUB, get=net_with(key=other_key()))
    with pytest.raises(UpdateError):
        feed.fetch_release(FEED_URL, None, get=net_with())


def test_a_signed_but_unusable_feed_is_refused() -> None:
    net = FakeNet()
    body = json.dumps(feed_doc(DMG, schema=9)).encode()
    net.serve(FEED_URL, body)
    net.serve(FEED_URL + ".sig", sign(body))
    with pytest.raises(UpdateError, match="not usable"):
        feed.fetch_release(FEED_URL, PUB, get=net)


def test_offline_errors_and_http_status() -> None:
    with pytest.raises(UpdateError, match="reach"):
        feed.fetch_release(FEED_URL, PUB, get=FakeNet())
    with pytest.raises(UpdateError, match="404"):
        feed.fetch_release(FEED_URL, PUB, get=lambda url, **k: FakeResponse(url, b"", 404))


def test_http_and_bad_redirects_are_refused() -> None:
    net = net_with()
    with pytest.raises(UpdateError, match="isn't allowed"):
        feed.fetch_release("http://updates.example/feed.json", PUB, get=net)
    assert net.requested == []
    hop = FakeResponse("http://evil.example/feed.json", b"")
    with pytest.raises(UpdateError, match="redirected"):
        feed.fetch_release(FEED_URL, PUB, get=lambda url, **k: FakeResponse(url, net.files[url], history=[hop]))


def test_plain_http_to_localhost_only_in_dev() -> None:
    url = "http://127.0.0.1:8000/feed.json"
    net = FakeNet()
    net.publish(DMG, feed_url=url)
    doc = json.loads(net.files[url])
    doc["assets"][0]["url"] = doc["assets"][0]["sig_url"] = "http://127.0.0.1:8000/a.dmg"
    body = json.dumps(doc).encode()
    net.serve(url, body)
    net.serve(url + ".sig", sign(body))
    assert feed.fetch_release(url, PUB, get=net, http_ok=True).version == "2.0"
    with pytest.raises(UpdateError):
        feed.fetch_release(url, PUB, get=net, http_ok=False)


def test_a_feed_over_the_size_cap_is_refused() -> None:
    net = FakeNet()
    net.serve(FEED_URL, b"x" * 300_000)
    with pytest.raises(UpdateError, match="more than expected"):
        feed.fetch_release(FEED_URL, PUB, get=net)


# ---------------------------------------------------------------- downloading
def release(net: FakeNet):  # type: ignore[no-untyped-def]
    return feed.fetch_release(FEED_URL, PUB, get=net).asset_for("arm64")


def test_a_good_download_is_verified_and_kept(isolated_dirs: Path) -> None:
    net = net_with()
    seen: list[int] = []
    path = feed.download_asset(release(net), PUB, get=net, progress=lambda done, total: seen.append(done))
    assert path.read_bytes() == DMG and path.suffix == ".dmg" and seen[-1] == len(DMG)
    assert path.parent == paths.data_dir() / "updates" / "download"
    feed.clean_downloads()
    assert not path.exists()


def leftovers() -> list[Path]:
    return list((paths.data_dir() / "updates" / "download").glob("*"))


def test_a_tampered_download_is_refused_and_removed(isolated_dirs: Path) -> None:
    net = net_with()
    asset = release(net)
    net.serve(DMG_URL, DMG[:-1] + b"X")                          # same size, other bytes: sha256 differs
    with pytest.raises(UpdateError, match="doesn't match"):
        feed.download_asset(asset, PUB, get=net)
    assert leftovers() == []


def test_a_wrong_size_is_refused(isolated_dirs: Path) -> None:
    net = net_with()
    asset = release(net)
    net.serve(DMG_URL, DMG + b"more")
    with pytest.raises(UpdateError, match="more than expected"):
        feed.download_asset(asset, PUB, get=net)
    net.serve(DMG_URL, DMG[:-5])
    with pytest.raises(UpdateError, match="doesn't match"):
        feed.download_asset(asset, PUB, get=net)
    assert leftovers() == []


def test_the_sha256_must_match_even_when_the_signature_is_good(isolated_dirs: Path) -> None:
    other = b"a different image" * 50
    net = net_with()
    asset = release(net)
    net.serve(DMG_URL, other)
    net.serve(DMG_URL + ".sig", sign(other))                     # validly signed, but not what the feed promised
    with pytest.raises(UpdateError):
        feed.download_asset(asset, PUB, get=net)
    assert leftovers() == []


def test_a_bad_image_signature_is_refused_and_removed(isolated_dirs: Path) -> None:
    net = net_with()
    asset = release(net)
    for bad in (sign(DMG, other_key()), b"junk", sign(DMG)[:-1] + bytes([sign(DMG)[-1] ^ 1])):
        net.serve(DMG_URL + ".sig", bad)
        with pytest.raises(UpdateError, match="isn't signed"):
            feed.download_asset(asset, PUB, get=net)
    assert leftovers() == []


def test_the_sha256_in_the_feed_is_what_is_compared(isolated_dirs: Path) -> None:
    net = net_with()
    assert release(net).sha256 == hashlib.sha256(DMG).hexdigest()


# ---------------------------------------------------------------- failed versions
def test_failed_versions_are_remembered(isolated_dirs: Path) -> None:
    assert failed.failed_versions() == [] and not failed.is_failed("2.0")
    failed.remember("2.0")
    failed.remember("2.0.0")                                       # the same version
    failed.remember("junk")
    assert failed.failed_versions() == ["2.0"]
    assert failed.is_failed("2.0.0") and not failed.is_failed("2.1")
    failed.forget("2.0")
    assert not failed.is_failed("2.0")


def test_a_damaged_failed_file_counts_as_empty(isolated_dirs: Path) -> None:
    (paths.data_dir() / "updates").mkdir()
    (paths.data_dir() / "updates" / "failed.json").write_text("{not json")
    assert failed.failed_versions() == [] and not failed.is_failed("1.0")
    failed.remember("1.0")
    assert failed.is_failed("1.0")
