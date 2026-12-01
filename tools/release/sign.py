#!/usr/bin/env python3
"""Sign a file with the release key: writes <file>.sig (base64 of the raw 64-byte Ed25519 signature).

The key comes from --key FILE (PEM) or the environment variable PIXELCAT_RELEASE_SIGNING_KEY (PEM text).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _keys import key_from_env_or_file, sign_bytes  # noqa: E402


def sign_file(path: Path, key) -> Path:
    sig_path = path.with_name(path.name + ".sig")
    sig_path.write_text(sign_bytes(key, path.read_bytes()))
    return sig_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("file", type=Path)
    ap.add_argument("--key", help="PEM private key file (default: env PIXELCAT_RELEASE_SIGNING_KEY)")
    args = ap.parse_args(argv)
    try:
        key = key_from_env_or_file(args.key)
    except (ValueError, OSError) as exc:
        print(f"sign: {exc}", file=sys.stderr)
        return 2
    print(f"signed: {sign_file(args.file, key)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
