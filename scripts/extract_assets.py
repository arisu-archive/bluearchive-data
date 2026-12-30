#!/usr/bin/env python3

import argparse
import base64
from collections.abc import Iterable
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

import release_manifest


VERSION_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
SENSITIVE_NAMES = {"id_ed25519", "id_rsa"}
SENSITIVE_SUFFIXES = {".jks", ".key", ".keystore", ".p12", ".pem", ".pfx"}
SCAN_CHUNK_SIZE = 64 * 1024
SERVERS = {
    "global": {
        "package": "com.nexon.bluearchive",
        "key_args": ("keys", "--json", "--server", "asia"),
        "encrypted_dir": "Preload/TableBundles",
        "encrypted": (
            "Battle.zip",
            "Excel.zip",
            "ExcelDB.db",
            "Module.zip",
            "LogicEffectDataDBSchema.db",
            "LevelSkillDataDBSchema.db",
            "SkillVisualEffectDataDBSchema.db",
        ),
        "plain_dir": "GameData/TableBundles",
        "plain": ("ConquestMap.zip", "HexaMap.zip"),
    },
    "japan": {
        "package": "com.YostarJP.BlueArchive",
        "key_args": ("keys", "--json"),
        "encrypted_dir": "TableBundles",
        "encrypted": (
            "Battle.zip",
            "Excel.zip",
            "ExcelDB.db",
            "Module.zip",
            "ConquestMap.zip",
            "HexaMap.zip",
            "LogicEffectDataDBSchema.db",
            "LevelSkillDataDBSchema.db",
            "SkillVisualEffectDataDBSchema.db",
        ),
        "plain_dir": "",
        "plain": (),
    },
}


def _secret_needles(
    secret: bytes | Iterable[bytes],
) -> tuple[tuple[bytes, ...], tuple[bytes, ...]]:
    if isinstance(secret, (bytes, bytearray, memoryview)):
        raw = bytes(secret)
        if not raw:
            raise ValueError("secret key must not be empty")
        hex_lower = raw.hex().encode("ascii")
        b64_std = base64.b64encode(raw)
        b64_url = base64.urlsafe_b64encode(raw)
        exact = tuple(
            dict.fromkeys(
                needle
                for needle in (
                    raw,
                    b64_std,
                    b64_std.rstrip(b"="),
                    b64_url,
                    b64_url.rstrip(b"="),
                )
                if needle
            )
        )
        return exact, (hex_lower,)

    exact_list: list[bytes] = []
    for item in secret:
        raw_item = bytes(item)
        if not raw_item:
            raise ValueError("secret key must not be empty")
        exact_list.append(raw_item)
    if not exact_list:
        raise ValueError("secret key must not be empty")
    return tuple(dict.fromkeys(exact_list)), ()


def scan_workspace(
    root: Path,
    secret: bytes | Iterable[bytes],
    *,
    chunk_size: int = SCAN_CHUNK_SIZE,
) -> None:
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    exact_needles, ci_needles = _secret_needles(secret)
    overlap = max(len(needle) for needle in (*exact_needles, *ci_needles)) - 1
    for path in root.rglob("*"):
        if ".git" in path.relative_to(root).parts:
            continue
        if path.name.lower() in SENSITIVE_NAMES or path.suffix.lower() in SENSITIVE_SUFFIXES:
            raise ValueError("workspace contains sensitive key material")
        if not path.is_file():
            continue
        previous = b""
        with path.open("rb") as handle:
            while chunk := handle.read(chunk_size):
                data = previous + chunk
                if any(needle in data for needle in exact_needles):
                    raise ValueError("workspace contains sensitive key material")
                if ci_needles:
                    lowered = data.lower()
                    if any(needle in lowered for needle in ci_needles):
                        raise ValueError("workspace contains sensitive key material")
                previous = data[-overlap:] if overlap else b""


def run_quiet(
    command: list[str],
    cwd: Path,
    *,
    input_data: str | bytes | None = None,
) -> None:
    tool = Path(command[0]).name if command else "command"
    stdin_bytes = (
        input_data.encode("utf-8") if isinstance(input_data, str) else input_data
    )
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            input=stdin_bytes,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(
            f"asset extraction command ({tool}) failed to start: "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    if result.returncode == 0:
        return

    raise RuntimeError(
        f"asset extraction command ({tool}) failed with exit code "
        f"{result.returncode} (output suppressed)"
    )


def load_sqlcipher_key(
    key_tool: str,
    key_args: tuple[str, ...],
    key_path: Path,
) -> tuple[bytes, str]:
    try:
        result = subprocess.run(
            [key_tool, *key_args, "--key", str(key_path)],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(
            f"key tool failed to start: {exc.strerror or type(exc).__name__}"
        ) from None
    if result.returncode != 0:
        raise RuntimeError(
            f"key tool failed with exit code {result.returncode} (output suppressed)"
        )
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("key tool returned an invalid SQLCipher key") from None
    if not isinstance(payload, dict):
        raise ValueError("key tool returned an invalid SQLCipher key")
    sqlcipher_key_hex = payload.get("key", "")
    if (
        not isinstance(sqlcipher_key_hex, str)
        or not sqlcipher_key_hex
        or "\n" in sqlcipher_key_hex
        or "\r" in sqlcipher_key_hex
    ):
        raise ValueError("key tool returned an invalid SQLCipher key")
    try:
        sqlcipher_key_bytes = bytes.fromhex(sqlcipher_key_hex)
    except ValueError:
        raise ValueError("key tool returned an invalid SQLCipher key") from None
    if not sqlcipher_key_bytes or sqlcipher_key_hex.lower() != sqlcipher_key_bytes.hex():
        raise ValueError("key tool returned an invalid SQLCipher key")
    return sqlcipher_key_bytes, sqlcipher_key_hex


def mask_secret(key_bytes: bytes, key_hex: str = "") -> None:
    hex_lower = key_bytes.hex()
    b64_std = base64.b64encode(key_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(key_bytes).decode("ascii")
    seen: set[str] = set()
    for value in (
        b64_std,
        b64_std.rstrip("="),
        b64_url,
        b64_url.rstrip("="),
        hex_lower,
        hex_lower.upper(),
        key_hex,
    ):
        if value and value not in seen:
            seen.add(value)
            print(f"::add-mask::{value}", flush=True)


def remove_stale_output(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.exists():
        shutil.rmtree(target)


def extract_server_assets(
    *,
    server: str,
    download_dir: Path,
    output_dir: Path,
    assets_dumper: str,
    sqlcipher_key_bytes: bytes,
) -> None:
    config = SERVERS[server]
    sqlcipher_key = base64.b64encode(sqlcipher_key_bytes).decode("ascii")
    key_stdin = f"{sqlcipher_key}\n"

    try:
        for archive in config["encrypted"]:
            archive_path = download_dir / config["encrypted_dir"] / archive
            if not archive_path.is_file():
                raise FileNotFoundError(f"missing downloaded asset archive: {archive}")
            remove_stale_output(output_dir / Path(archive).stem)
            run_quiet(
                [
                    assets_dumper,
                    "x",
                    "-s",
                    server,
                    "-i",
                    str(archive_path),
                    "-o",
                    str(output_dir),
                    "--key-stdin",
                ],
                output_dir,
                input_data=key_stdin,
            )

        for archive in config["plain"]:
            archive_path = download_dir / config["plain_dir"] / archive
            if not archive_path.is_file():
                raise FileNotFoundError(f"missing downloaded asset archive: {archive}")
            remove_stale_output(output_dir / Path(archive).stem)
            run_quiet(
                [
                    assets_dumper,
                    "x",
                    "-s",
                    server,
                    "-i",
                    str(archive_path),
                    "-o",
                    str(output_dir),
                ],
                output_dir,
            )
    finally:
        if output_dir.exists():
            scan_workspace(output_dir, sqlcipher_key_bytes)


def main() -> None:
    parser = argparse.ArgumentParser(description="Decrypt downloaded asset bundles")
    parser.add_argument("--server", choices=tuple(SERVERS), required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--patch", required=True)
    parser.add_argument("--download-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--assets-dumper", required=True)
    parser.add_argument("--key-tool", required=True)
    args = parser.parse_args()

    if not VERSION_PATTERN.fullmatch(args.version):
        raise ValueError("version has an invalid format")
    if not VERSION_PATTERN.fullmatch(args.patch):
        raise ValueError("patch has an invalid format")

    config = SERVERS[args.server]
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    with tempfile.TemporaryDirectory(prefix="sqlcipher-key-", dir=runner_temp) as temporary:
        key_path = Path(temporary, "key.pem")
        url = (
            f"https://ba.pokeguy.dev/{config['package']}/"
            f"{args.version}/key.pem"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "bluearchive-data-ci"})
        with urllib.request.urlopen(request, timeout=30) as response:
            public_key = response.read(1024 * 1024 + 1)
        if len(public_key) > 1024 * 1024 or b"-----BEGIN PUBLIC KEY-----" not in public_key:
            raise ValueError("downloaded key is not a valid public-key PEM")
        key_path.write_bytes(public_key)
        key_path.chmod(0o600)

        sqlcipher_key_bytes, sqlcipher_key_hex = load_sqlcipher_key(
            args.key_tool, config["key_args"], key_path
        )
        mask_secret(sqlcipher_key_bytes, sqlcipher_key_hex)

        extract_server_assets(
            server=args.server,
            download_dir=args.download_dir,
            output_dir=args.output_dir,
            assets_dumper=args.assets_dumper,
            sqlcipher_key_bytes=sqlcipher_key_bytes,
        )
        release_manifest.write_manifest(
            args.output_dir,
            kind="assets",
            region=args.server,
            client=args.version,
            revision=args.patch,
        )


if __name__ == "__main__":
    main()
