#!/usr/bin/env python3
"""Verify a release: feed.json.sig and the dmg's .sig against a public key, and the feed's sha256/size.

  verify.py --public-key B64 --feed dist/feed.json --dmg dist/PixelCat-1.2.0-arm64.dmg
(expects feed.json.sig and <dmg>.sig next to the files; exit 0 only if everything checks out)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _keys import public_key_from_b64, verify_bytes  # noqa: E402


def verify_release(public_b64: str, feed_path: Path, dmg_path: Path) -> list[str]:
    """Return the list of problems (empty = all good)."""
    problems: list[str] = []
    public = public_key_from_b64(public_b64)
    feed_bytes = feed_path.read_bytes()
    dmg_bytes = dmg_path.read_bytes()
    for name, data, path in (("feed", feed_bytes, feed_path), ("dmg", dmg_bytes, dmg_path)):
        sig = path.with_name(path.name + ".sig")
        if not sig.exists():
            problems.append(f"{sig.name} is missing")
        elif not verify_bytes(public, data, sig.read_text()):
            problems.append(f"{name} signature does not verify")
    try:
        asset = json.loads(feed_bytes)["assets"][0]
        if asset["sha256"] != hashlib.sha256(dmg_bytes).hexdigest():
            problems.append("feed sha256 does not match the dmg")
        if asset["size"] != len(dmg_bytes):
            problems.append("feed size does not match the dmg")
        if not asset["url"].endswith("/" + dmg_path.name) or asset["sig_url"] != asset["url"] + ".sig":
            problems.append("feed urls do not point at the dmg and its .sig")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        problems.append(f"feed.json is malformed: {exc!r}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--public-key", required=True, help="base64 raw Ed25519 public key")
    ap.add_argument("--feed", required=True, type=Path)
    ap.add_argument("--dmg", required=True, type=Path)
    args = ap.parse_args(argv)
    try:
        problems = verify_release(args.public_key, args.feed, args.dmg)
    except (ValueError, OSError) as exc:
        problems = [str(exc)]
    for p in problems:
        print(f"verify: {p}", file=sys.stderr)
    if not problems:
        print("verify: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
