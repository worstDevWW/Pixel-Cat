#!/usr/bin/env python3
"""Generate the Ed25519 release signing key pair (run once, by the maintainer).

The private key (PEM, mode 0600) is written OUTSIDE the repository and never overwritten.
Prints the public key line for pixelcat/updates/keys.py and the command that stores the
private key as the GitHub secret the release workflow signs with.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _keys import KEY_ENV, public_b64  # noqa: E402

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

DEFAULT_PATH = "~/.pixelcat/release-signing-key.pem"
REPO_ROOT = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=DEFAULT_PATH, help=f"private key file (default {DEFAULT_PATH}); must be outside the repo")
    ap.add_argument("--repo", default="worstDevWW/Pixel-Cat", help="GitHub repository for the gh secret command")
    args = ap.parse_args(argv)
    out = Path(args.out).expanduser().resolve()
    if out == REPO_ROOT or REPO_ROOT in out.parents:
        print(f"refusing to write the private key inside the repository ({out})", file=sys.stderr)
        return 2
    if out.exists():
        print(f"{out} already exists: not overwriting. Pick another --out or delete it on purpose.", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    pub = public_b64(key)
    print(f"private key written to {out} (mode 0600). Back it up; never commit it.")
    print(f"public key (base64, raw 32 bytes): {pub}\n")
    print("1. Put this line into pixelcat/updates/keys.py and commit it:")
    print(f'   RELEASE_PUBLIC_KEY = "{pub}"\n')
    print("2. Store the private key as the repository secret the release workflow signs with:")
    print(f"   gh secret set {KEY_ENV} --repo {args.repo} < {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
