#!/usr/bin/env python3

import json
from pathlib import Path

MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1


def write_manifest(
    directory: Path,
    *,
    kind: str,
    region: str,
    client: str,
    revision: str,
) -> None:
    payload = {
        "format": MANIFEST_FORMAT,
        "kind": kind,
        "region": region,
        "client": client,
        "revision": revision,
    }
    (directory / MANIFEST_NAME).write_bytes(
        (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    )
