#!/usr/bin/env python3
"""Write feed.json (schema 1) for a release: the app's update feed, signed separately with sign.py.

  make_feed.py --version 1.2.0 --dmg dist/PixelCat-1.2.0-arm64.dmg --out dist/feed.json [--notes TEXT]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

DEFAULT_REPO = "worstDevWW/Pixel-Cat"


def build_feed(version: str, dmg: Path, notes: str, repo: str = DEFAULT_REPO, published: str | None = None) -> bytes:
    """The exact feed bytes: sorted keys, 2-space indent, UTF-8, trailing newline (deterministic)."""
    data = dmg.read_bytes()
    base = f"https://github.com/{repo}/releases/download/v{quote(version)}/{quote(dmg.name)}"
    feed = {
        "schema": 1,
        "version": version,
        "notes": notes,
        "published": published or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "min_macos": "14.0",
        "assets": [{
            "arch": "arm64",
            "url": base,
            "sig_url": base + ".sig",
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }],
    }
    return (json.dumps(feed, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", required=True)
    ap.add_argument("--dmg", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--notes", default="", help="release notes (default: 'Pixel Cat <version>')")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--published", help="UTC ISO timestamp (default: now)")
    args = ap.parse_args(argv)
    args.out.write_bytes(build_feed(args.version, args.dmg, args.notes.strip() or f"Pixel Cat {args.version}",
                                    args.repo, args.published))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
