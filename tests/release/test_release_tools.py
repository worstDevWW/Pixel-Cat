"""The release tools (tools/release): sign -> verify roundtrip, tamper detection, feed content."""
from __future__ import annotations

import base64
import json
import stat
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools" / "release"
sys.path.insert(0, str(TOOLS))

import _keys  # noqa: E402
import make_feed  # noqa: E402
import make_keys  # noqa: E402
import sign  # noqa: E402
import verify  # noqa: E402

TEST_KEY = Path(__file__).resolve().parents[1] / "fixtures" / "TEST-ONLY-update-signing-key.pem"


@pytest.fixture()
def key():
    return _keys.load_private_key(TEST_KEY.read_text())


@pytest.fixture()
def release(tmp_path, key):
    dmg = tmp_path / "PixelCat-1.2.0-arm64.dmg"
    dmg.write_bytes(b"not really a dmg" * 100)
    feed = tmp_path / "feed.json"
    assert make_feed.main(["--version", "1.2.0", "--dmg", str(dmg), "--out", str(feed),
                           "--published", "2026-01-02T03:04:05Z"]) == 0
    sign.sign_file(dmg, key)
    sign.sign_file(feed, key)
    return dmg, feed, _keys.public_b64(key)


def test_sig_is_base64_of_64_raw_bytes(release):
    dmg, _, _ = release
    assert len(base64.b64decode(dmg.with_name(dmg.name + ".sig").read_text().strip())) == 64


def test_roundtrip_verifies(release):
    dmg, feed, pub = release
    assert verify.verify_release(pub, feed, dmg) == []
    assert verify.main(["--public-key", pub, "--feed", str(feed), "--dmg", str(dmg)]) == 0


def test_tampered_dmg_or_feed_is_rejected(release):
    dmg, feed, pub = release
    dmg.write_bytes(dmg.read_bytes() + b"x")
    problems = verify.verify_release(pub, feed, dmg)
    assert "dmg signature does not verify" in problems and "feed sha256 does not match the dmg" in problems
    dmg.write_bytes(dmg.read_bytes()[:-1])
    feed.write_bytes(feed.read_bytes().replace(b"1.2.0", b"9.9.9", 1))
    assert "feed signature does not verify" in verify.verify_release(pub, feed, dmg)


def test_wrong_public_key_is_rejected(release):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    dmg, feed, _ = release
    other = _keys.public_b64(Ed25519PrivateKey.generate())
    assert verify.main(["--public-key", other, "--feed", str(feed), "--dmg", str(dmg)]) == 1


def test_feed_fields_and_determinism(release):
    dmg, feed, _ = release
    data = json.loads(feed.read_bytes())
    asset = data["assets"][0]
    assert {k: data[k] for k in ("schema", "version", "published", "min_macos")} == {
        "schema": 1, "version": "1.2.0", "published": "2026-01-02T03:04:05Z", "min_macos": "14.0"}
    assert data["notes"] == "Pixel Cat 1.2.0"
    assert asset["arch"] == "arm64" and asset["size"] == dmg.stat().st_size
    base = "https://github.com/worstDevWW/Pixel-Cat/releases/download/v1.2.0/PixelCat-1.2.0-arm64.dmg"
    assert asset["url"] == base and asset["sig_url"] == base + ".sig"
    again = make_feed.build_feed("1.2.0", dmg, "Pixel Cat 1.2.0", published="2026-01-02T03:04:05Z")
    assert again == feed.read_bytes()


def test_sign_reads_key_from_environment(tmp_path, monkeypatch, key):
    f = tmp_path / "x.bin"
    f.write_bytes(b"data")
    monkeypatch.setenv(_keys.KEY_ENV, TEST_KEY.read_text())
    assert sign.main([str(f)]) == 0
    assert _keys.verify_bytes(key.public_key(), b"data", (tmp_path / "x.bin.sig").read_text())
    monkeypatch.setenv(_keys.KEY_ENV, "")
    assert sign.main([str(f)]) == 2


def test_make_keys_writes_private_key_0600_and_never_overwrites(tmp_path, capsys):
    out = tmp_path / "k" / "key.pem"
    assert make_keys.main(["--out", str(out)]) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 or sys.platform == "win32"
    pub = _keys.public_b64(_keys.load_private_key(out.read_text()))
    assert f'RELEASE_PUBLIC_KEY = "{pub}"' in capsys.readouterr().out
    before = out.read_bytes()
    assert make_keys.main(["--out", str(out)]) == 2 and out.read_bytes() == before


def test_make_keys_refuses_a_path_inside_the_repo():
    assert make_keys.main(["--out", str(make_keys.REPO_ROOT / "key.pem")]) == 2
