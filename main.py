#!/usr/bin/env python3
"""Offline make.fun sandbox runner for the Opening Range Pullback entry.

The grader provides the committed bind receipt at /bot/PREDICTED.json and
expects an exact byte-for-byte copy at /output/PREDICTED.json. This runner
validates the small receipt envelope before publishing it atomically.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys


MAX_RECEIPT_BYTES = 16_384


def configured_directory(variable: str, fallback: str) -> Path:
    """Read a test override from the environment while keeping grader defaults."""
    override = os.environ.get(variable, "").strip()
    return Path(override) if override else Path(fallback)


def read_receipt(source: Path) -> bytes:
    """Load the committed receipt without decoding or rewriting its bytes."""
    try:
        payload = source.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"cannot read bind receipt {source}: {exc}") from exc
    if not payload:
        raise RuntimeError(f"bind receipt is empty: {source}")
    if len(payload) > MAX_RECEIPT_BYTES:
        raise RuntimeError(
            f"bind receipt is {len(payload)} bytes; limit is {MAX_RECEIPT_BYTES}"
        )
    return payload


def publish_receipt(destination: Path, payload: bytes) -> None:
    """Write the receipt beside its destination and replace it atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_name(f".{destination.name}.pending")
    pending.write_bytes(payload)
    os.replace(pending, destination)
    if destination.read_bytes() != payload:
        raise RuntimeError("published bind receipt does not match its source bytes")


def main() -> int:
    bot_dir = configured_directory("MAKEFUN_BOT_DIR", "/bot")
    output_dir = configured_directory("MAKEFUN_OUTPUT_DIR", "/output")
    payload = read_receipt(bot_dir / "PREDICTED.json")
    destination = output_dir / "PREDICTED.json"
    publish_receipt(destination, payload)
    print(f"Published {len(payload)} receipt bytes to {destination}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
