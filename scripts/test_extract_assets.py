#!/usr/bin/env python3

import base64
import fnmatch
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_assets  # noqa: E402

BATTLE_DBS = (
    "LogicEffectDataDBSchema.db",
    "LevelSkillDataDBSchema.db",
    "SkillVisualEffectDataDBSchema.db",
)


def expand_braces(pattern: str) -> list[str]:
    """Expand nested shell-style brace expressions like a/{b,{c,d}}."""
    depth = 0
    open_idx = -1
    for index, ch in enumerate(pattern):
        if ch == "{":
            if depth == 0:
                open_idx = index
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                raise ValueError(f"unmatched closing brace in {pattern!r}")
            if depth == 0:
                prefix = pattern[:open_idx]
                body = pattern[open_idx + 1 : index]
                suffix = pattern[index + 1 :]
                parts: list[str] = []
                start = 0
                inner_depth = 0
                for pos, inner_ch in enumerate(body):
                    if inner_ch == "{":
                        inner_depth += 1
                    elif inner_ch == "}":
                        inner_depth -= 1
                    elif inner_ch == "," and inner_depth == 0:
                        parts.append(body[start:pos])
                        start = pos + 1
                parts.append(body[start:])
                results: list[str] = []
                for part in parts:
                    results.extend(expand_braces(prefix + part + suffix))
                return results
    if depth != 0:
        raise ValueError(f"unmatched opening brace in {pattern!r}")
    return [pattern]


def read_download_filter(workflow_path: Path) -> str:
    content = workflow_path.read_text(encoding="utf-8")
    match = re.search(r'^\s*download_filter:\s*"([^"]+)"\s*$', content, re.MULTILINE)
    if not match:
        raise AssertionError(f"download_filter not found in {workflow_path}")
    return match.group(1)


def expected_server_paths(server: str) -> list[str]:
    config = extract_assets.SERVERS[server]
    paths: list[str] = []
    for archive in config["encrypted"]:
        paths.append(
            f"{config['encrypted_dir']}/{archive}" if config["encrypted_dir"] else archive
        )
    for archive in config["plain"]:
        paths.append(
            f"{config['plain_dir']}/{archive}" if config["plain_dir"] else archive
        )
    return paths


def write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class WorkflowContractTests(unittest.TestCase):
    def test_download_filter_parity_with_extract_assets(self) -> None:
        cases = [
            ("japan", REPO_ROOT / ".github/workflows/japan.yml", "TableBundles"),
            ("global", REPO_ROOT / ".github/workflows/global.yml", "Preload/TableBundles"),
        ]
        for server, workflow_path, battle_dir in cases:
            with self.subTest(server=server):
                expanded = expand_braces(read_download_filter(workflow_path))
                self.assertEqual(len(expanded), len(set(expanded)), "duplicate filter entries")

                expected = expected_server_paths(server)
                self.assertEqual(len(expected), len(set(expected)), "duplicate server entries")
                self.assertEqual(set(expanded), set(expected))

                for db_name in BATTLE_DBS:
                    self.assertIn(db_name, extract_assets.SERVERS[server]["encrypted"])
                    self.assertNotIn(db_name, extract_assets.SERVERS[server]["plain"])
                    self.assertIn(f"{battle_dir}/{db_name}", expanded)

        # Preserve plain/encrypted distinction on global.
        self.assertEqual(
            extract_assets.SERVERS["global"]["plain_dir"],
            "GameData/TableBundles",
        )
        self.assertEqual(
            set(extract_assets.SERVERS["global"]["plain"]),
            {"ConquestMap.zip", "HexaMap.zip"},
        )
        self.assertEqual(extract_assets.SERVERS["japan"]["plain"], ())

    def test_update_server_workflow_archives_before_splitting(self) -> None:
        content = (REPO_ROOT / ".github/workflows/update-server.yml").read_text(
            encoding="utf-8"
        )
        extract_pos = content.index("- name: Extract assets")
        archive_pos = content.index("- name: Create release archive")
        split_pos = content.index("- name: Split oversized JSON files")
        self.assertLess(extract_pos, archive_pos)
        self.assertLess(archive_pos, split_pos)
        extract_step = content[extract_pos:archive_pos]
        for tok in (
            "scripts/extract_assets.py",
            "PATCH: ${{ steps.version.outputs.patch }}",
            '--patch "$PATCH"',
        ):
            self.assertIn(tok, extract_step)

    def test_ci_workflow_runs_python_unit_tests_offline(self) -> None:
        content = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("actionlint", content)
        self.assertIn("compileall", content)
        self.assertIn("unittest discover -s scripts", content)

    def test_rawdata_download_filter_contracts(self) -> None:
        cases = [
            ("japan", "TableBundles/{TableCatalog.bytes,*.zip}",
             ["TableBundles/TableCatalog.bytes", "TableBundles/*.zip"],
             ["TableBundles/TableCatalog.bytes", "TableBundles/TablePatchPack_GroundGrid_1.zip",
              "TableBundles/TablePack_FutureRawdata.zip"],
             ["TableBundles/ExcelDB.db", "Catalog/TableBundles/TableCatalog.bytes",
              "Preload/TableBundles/TablePatchPack_GroundGrid_1.zip"]),
            ("global", "{Catalog/TableBundles/TableCatalog.bytes,{Preload,GameData}/TableBundles/*.zip}",
             ["Catalog/TableBundles/TableCatalog.bytes", "Preload/TableBundles/*.zip", "GameData/TableBundles/*.zip"],
             ["Catalog/TableBundles/TableCatalog.bytes", "Preload/TableBundles/TablePatchPack_GroundGrid_1.zip",
              "GameData/TableBundles/TablePatchPack_RootMotion_1.zip"],
             ["TableBundles/TableCatalog.bytes", "Preload/TableBundles/ExcelDB.db",
              "GameData/TableBundles/TableCatalog.bytes"]),
        ]
        for server, expected_raw, expected_expanded, good, bad in cases:
            with self.subTest(server=server):
                text = (REPO_ROOT / f".github/workflows/{server}.yml").read_text(encoding="utf-8")
                match = re.search(r'(?m)^\s*rawdata_download_filter:\s*"([^"]+)"\s*$', text)
                self.assertIsNotNone(match)
                self.assertEqual(match.group(1), expected_raw)
                expanded = expand_braces(match.group(1))
                self.assertEqual(expanded, expected_expanded)
                for s in good:
                    self.assertTrue(any(fnmatch.fnmatchcase(s, p) for p in expanded), s)
                for s in bad:
                    self.assertFalse(any(fnmatch.fnmatchcase(s, p) for p in expanded), s)

    def test_update_server_workflow_publish_rawdata_order_and_isolation(self) -> None:
        content = (REPO_ROOT / ".github/workflows/update-server.yml").read_text(encoding="utf-8")
        self.assertRegex(content, r"(?m)^\s*rawdata_download_filter:\n\s+type:\s*string\n\s+required:\s*true\s*$")
        p = {n: content.index(f"- name: {n}") for n in (
            "Create release archive", "Create GitHub release", "Create version pull request", "Publish rawdata")}
        self.assertTrue(p["Create release archive"] < p["Create GitHub release"] < p["Publish rawdata"])
        self.assertLess(p["Create version pull request"], p["Publish rawdata"])
        step = content[p["Publish rawdata"]:]
        for tok in ("if: steps.version.outputs.version != ''", "scripts/publish_rawdata.py",
                    "RAWDATA_DOWNLOAD_FILTER: ${{ inputs.rawdata_download_filter }}",
                    "LATEST_TAG: ${{ inputs.server }}-latest",
                    '--latest-tag "$LATEST_TAG"', '--assets-zip "$RUNNER_TEMP/assets.zip"',
                    "FORCE_UPDATE: ${{ inputs.force_update }}", "GH_TOKEN: ${{ github.token }}"):
            self.assertIn(tok, step)
        for forbidden in ("key_tool", "GITHUB_WORKSPACE/data"):
            self.assertNotIn(forbidden, step)

    def test_exactly_one_workflow_per_server(self) -> None:
        files = sorted(p for p in (REPO_ROOT / ".github/workflows").iterdir() if p.suffix in {".yml", ".yaml"})
        for server in ("japan", "global"):
            with self.subTest(server=server):
                hits = [p.name for p in files if re.search(rf"(?m)^\s*server:\s*{re.escape(server)}\s*$", p.read_text())]
                self.assertEqual(hits, [f"{server}.yml"])


class SecretHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        # Synthetic 32-byte key containing non-UTF-8 bytes, '+'/'/' in std base64,
        # and letters A-F in hex.
        self.raw_key = bytes(
            [
                0xFB, 0xEF, 0xBE, 0xAD, 0xDE, 0xCA, 0xFE, 0x99,
                0x80, 0xFF, 0x12, 0x34, 0x56, 0x78, 0x9A, 0xBC,
                0x01, 0x23, 0x45, 0x67, 0x89, 0xAB, 0xCD, 0xEF,
                0xFE, 0xDC, 0xBA, 0x98, 0x76, 0x54, 0x32, 0x10,
            ]
        )
        self.hex_lower = self.raw_key.hex()
        self.hex_upper = self.hex_lower.upper()
        self.hex_mixed = "".join(
            ch.upper() if i % 2 == 0 else ch.lower() for i, ch in enumerate(self.hex_lower)
        )
        self.b64_key = base64.b64encode(self.raw_key).decode("ascii")
        self.b64_unpadded = self.b64_key.rstrip("=")
        self.b64_urlsafe = base64.urlsafe_b64encode(self.raw_key).decode("ascii")

    def _assert_no_secret_in_exception(self, exc: BaseException) -> None:
        texts = [str(exc), repr(exc)]
        if exc.__cause__ is not None:
            texts.extend([str(exc.__cause__), repr(exc.__cause__)])
        combined = "\n".join(texts)
        for forbidden in (
            self.hex_lower,
            self.hex_upper,
            self.hex_mixed,
            self.b64_key,
            self.b64_unpadded,
            self.b64_urlsafe,
        ):
            self.assertNotIn(forbidden, combined)
        self.assertNotIn(self.raw_key, combined.encode("utf-8", errors="replace"))

    def test_run_quiet_suppresses_raw_hex_base64_and_command_args_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            leaky = tmp_path / "leaky_tool.py"
            write_executable(
                leaky,
                f"""#!{sys.executable}
import sys
raw = bytes.fromhex({self.hex_lower!r})
sys.stdout.buffer.write(b"stdout-raw:" + raw + b" hex:" + {self.hex_lower.encode()!r} + b"\\n")
sys.stderr.buffer.write(b"stderr-HEX:" + {self.hex_upper.encode()!r} + b" b64:" + {self.b64_key.encode()!r} + b"\\n")
sys.exit(2)
""",
            )
            with self.assertRaises(RuntimeError) as ctx:
                extract_assets.run_quiet(
                    [str(leaky), "--secret-arg", self.b64_key, self.hex_lower],
                    tmp_path,
                    input_data=f"{self.b64_key}\n",
                )
            self._assert_no_secret_in_exception(ctx.exception)
            self.assertNotIn("--secret-arg", str(ctx.exception))

    def test_run_quiet_missing_binary_sanitizes_command_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.assertRaises(RuntimeError) as ctx:
                extract_assets.run_quiet(
                    [str(tmp_path / "missing-tool"), "--key", self.b64_key, self.hex_upper],
                    tmp_path,
                )
            self._assert_no_secret_in_exception(ctx.exception)
            self.assertIsNone(ctx.exception.__cause__)

    def test_load_sqlcipher_key_sanitizes_failure_and_malformed_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pem = tmp_path / "key.pem"
            pem.write_text("-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----\n")

            failing_tool = tmp_path / "fail_key_tool.py"
            write_executable(
                failing_tool,
                f"""#!{sys.executable}
import sys
sys.stdout.buffer.write(bytes.fromhex({self.hex_lower!r}) + {self.b64_key.encode()!r})
sys.stderr.write({self.hex_upper!r})
sys.exit(1)
""",
            )
            with self.assertRaises(RuntimeError) as ctx:
                extract_assets.load_sqlcipher_key(str(failing_tool), (), pem)
            self._assert_no_secret_in_exception(ctx.exception)

            bad_json_tool = tmp_path / "bad_json_key_tool.py"
            write_executable(
                bad_json_tool,
                f"""#!{sys.executable}
import sys
sys.stdout.write("not-json:" + {self.hex_lower!r} + ":" + {self.b64_key!r})
""",
            )
            with self.assertRaises(ValueError) as ctx:
                extract_assets.load_sqlcipher_key(str(bad_json_tool), (), pem)
            self._assert_no_secret_in_exception(ctx.exception)

    def test_extract_server_assets_sanitizes_dumper_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir = root / "downloads"
            output_dir = root / "data"
            output_dir.mkdir()
            for rel in expected_server_paths("japan"):
                target = download_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"synthetic")

            leaky_dumper = root / "leaky-dumper"
            write_executable(
                leaky_dumper,
                f"""#!{sys.executable}
import base64, sys
stdin_b64 = sys.stdin.read().strip()
raw = base64.b64decode(stdin_b64)
sys.stdout.buffer.write(b"leaked-raw:" + raw + b"\\n")
sys.stderr.write("leaked-hex:" + raw.hex() + " " + raw.hex().upper() + " " + stdin_b64 + "\\n")
sys.exit(3)
""",
            )
            with self.assertRaises(RuntimeError) as ctx:
                extract_assets.extract_server_assets(
                    server="japan",
                    download_dir=download_dir,
                    output_dir=output_dir,
                    assets_dumper=str(leaky_dumper),
                    sqlcipher_key_bytes=self.raw_key,
                )
            self._assert_no_secret_in_exception(ctx.exception)

    def test_scan_workspace_catches_all_key_encodings_straddling_64kib(self) -> None:
        boundary = 64 * 1024
        encodings = [
            ("raw", self.raw_key),
            ("hex_lower", self.hex_lower.encode("ascii")),
            ("hex_upper", self.hex_upper.encode("ascii")),
            ("hex_mixed", self.hex_mixed.encode("ascii")),
            ("b64_padded", self.b64_key.encode("ascii")),
            ("b64_unpadded", self.b64_unpadded.encode("ascii")),
            ("b64_urlsafe", self.b64_urlsafe.encode("ascii")),
        ]
        for label, needle in encodings:
            for prefix_bytes in (1, len(needle) // 2, len(needle) - 1):
                with self.subTest(encoding=label, prefix_bytes=prefix_bytes):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        payload = (
                            b"A" * (boundary - prefix_bytes)
                            + needle
                            + b"B" * 1024
                        )
                        (root / "chunked.json").write_bytes(payload)
                        with self.assertRaises(ValueError):
                            extract_assets.scan_workspace(root, self.raw_key)

    def test_scan_workspace_clean_and_sensitive_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            # Files inside .git are ignored.
            (root / ".git" / "ignored.pem").write_bytes(self.b64_key.encode("ascii"))
            (root / "safe.json").write_text('{"data_list": [{"id": 1}]}\n', encoding="utf-8")
            extract_assets.scan_workspace(root, self.raw_key)

            for bad_name in ("id_rsa", "id_ed25519", "secret.pem", "db.key", "cert.p12"):
                with self.subTest(bad_name=bad_name):
                    bad_file = root / bad_name
                    bad_file.write_text("placeholder", encoding="utf-8")
                    try:
                        with self.assertRaises(ValueError):
                            extract_assets.scan_workspace(root, self.raw_key)
                    finally:
                        bad_file.unlink()


class OfflineDriverAndSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_key = bytes.fromhex(
            "00112233445566778899aabbccddeeff102132435465768798a9bacbdcedfe0f"
        )
        self.b64_key = base64.b64encode(self.raw_key).decode("ascii")

    def _create_fake_dumper(self, path: Path, invocations_log: Path) -> None:
        write_executable(
            path,
            f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
server = args[args.index("-s") + 1]
input_path = Path(args[args.index("-i") + 1])
output_dir = Path(args[args.index("-o") + 1])
used_key_stdin = "--key-stdin" in args
used_k_flag = "-k" in args or "--key" in args
stdin_val = sys.stdin.read() if used_key_stdin else ""

with open({str(invocations_log)!r}, "a", encoding="utf-8") as logf:
    logf.write(json.dumps({{
        "argv": args,
        "server": server,
        "archive": input_path.name,
        "used_key_stdin": used_key_stdin,
        "used_k_flag": used_k_flag,
        "stdin": stdin_val,
    }}) + "\\n")

stem = input_path.stem
dest = output_dir / stem
dest.mkdir(parents=True, exist_ok=True)
generation = os.environ.get("TEST_GENERATION", "gen1")

if input_path.name == "Excel.zip":
    (dest / "characterdialogemojiexceltable.json").write_text(
        json.dumps({{"data_list": [{{"Source": "FlatData", "Gen": generation, "Rows": 91}}]}}),
        encoding="utf-8",
    )
    (dest / "gachaselectpickupgroupexceltable.json").write_text(
        json.dumps({{"data_list": [{{"Source": "FlatData", "Gen": generation, "Rows": 9}}]}}),
        encoding="utf-8",
    )
elif input_path.name == "ExcelDB.db":
    (dest / "CharacterDialogEmojiExcel.json").write_text(
        json.dumps({{"data_list": [{{"Source": "MX.Data.Excel", "Gen": generation, "Rows": 414}}]}}),
        encoding="utf-8",
    )
    (dest / "GachaSelectPickupGroupExcel.json").write_text(
        json.dumps({{"data_list": [{{"Source": "MX.Data.Excel", "Gen": generation, "Rows": 218}}]}}),
        encoding="utf-8",
    )
elif input_path.name == "LogicEffectDataDBSchema.db":
    # Emit a >1 MiB document when requested so split_json can be exercised.
    if os.environ.get("TEST_OVERSIZED_BATTLE") == "1":
        items = [
            {{"GroupId": f"G_{{i:04d}}", "Level": 1, "Data": {{"$type": "TestEffect", "Pad": "x" * 2048}}}}
            for i in range(700)
        ]
    else:
        items = [{{"GroupId": "G_0001", "Level": 1, "Data": {{"$type": "TestEffect", "Gen": generation}}}}]
    (dest / "LogicEffect_PC.json").write_text(
        json.dumps({{"data_list": items}}, indent=2),
        encoding="utf-8",
    )
else:
    (dest / f"{{stem}}Table.json").write_text(
        json.dumps({{"data_list": [{{"Archive": input_path.name, "Gen": generation}}]}}),
        encoding="utf-8",
    )
""",
        )

    def _populate_downloads(self, download_dir: Path, server: str) -> None:
        for rel in expected_server_paths(server):
            target = download_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"synthetic-archive")

    def test_end_to_end_driver_stdin_stale_cleanup_same_name_tables_archive_and_split(
        self,
    ) -> None:
        for server in ("japan", "global"):
            with self.subTest(server=server), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                download_dir = root / "downloads"
                output_dir = root / "data"
                runner_temp = root / "temp"
                output_dir.mkdir()
                runner_temp.mkdir()
                self._populate_downloads(download_dir, server)

                # Seed stale outputs across existing and new battle DB dirs.
                for stale_dir in (
                    "Excel",
                    "ExcelDB",
                    "LogicEffectDataDBSchema",
                    "LevelSkillDataDBSchema",
                    "SkillVisualEffectDataDBSchema",
                ):
                    (output_dir / stale_dir).mkdir(parents=True, exist_ok=True)
                    (output_dir / stale_dir / "stale_removed.json").write_text(
                        '{"data_list": []}', encoding="utf-8"
                    )
                    (output_dir / stale_dir / "LogicEffect_PC_0.json").write_text(
                        '{"data_list": []}', encoding="utf-8"
                    )
                # Unrelated file outside extracted stems must remain untouched.
                (output_dir / "README.md").write_text("keep", encoding="utf-8")
                # Seed an older manifest that must be replaced on extraction.
                (output_dir / "manifest.json").write_text(
                    '{"format":1,"kind":"assets","region":"old","client":"0.0.0","revision":"stale"}\n',
                    encoding="utf-8",
                )

                invocations_log = root / "invocations.jsonl"
                fake_dumper = root / "assets-dumper"
                self._create_fake_dumper(fake_dumper, invocations_log)

                fake_key_tool = root / "key-tool"
                write_executable(
                    fake_key_tool,
                    f"""#!{sys.executable}
import json
print(json.dumps({{"key": {self.raw_key.hex()!r}}}))
""",
                )

                fake_pem = b"-----BEGIN PUBLIC KEY-----\nSYNTHETIC\n-----END PUBLIC KEY-----\n"

                class FakeResponse(io.BytesIO):
                    def __enter__(self) -> "FakeResponse":
                        return self

                    def __exit__(self, *args: object) -> None:
                        self.close()

                version = "1.75.479435" if server == "japan" else "1.96.484093"
                patch_gen1 = "r99_patch1" if server == "japan" else "1823"
                patch_gen2 = "r99_patch2" if server == "japan" else "1824"

                def run_cli(generation: str, *, patch: str, oversized: bool = False) -> None:
                    env_updates = {
                        "RUNNER_TEMP": str(runner_temp),
                        "TEST_GENERATION": generation,
                        "TEST_OVERSIZED_BATTLE": "1" if oversized else "0",
                    }
                    argv = [
                        "extract_assets.py",
                        "--server",
                        server,
                        "--version",
                        version,
                        "--patch",
                        patch,
                        "--download-dir",
                        str(download_dir),
                        "--output-dir",
                        str(output_dir),
                        "--assets-dumper",
                        str(fake_dumper),
                        "--key-tool",
                        str(fake_key_tool),
                    ]
                    with (
                        mock.patch.dict(os.environ, env_updates, clear=False),
                        mock.patch.object(sys, "argv", argv),
                        mock.patch.object(
                            extract_assets.urllib.request,
                            "urlopen",
                            return_value=FakeResponse(fake_pem),
                        ),
                        mock.patch("sys.stdout", new_callable=io.StringIO),
                    ):
                        extract_assets.main()

                # First extraction run.
                run_cli("gen1", patch=patch_gen1, oversized=False)
                manifest_gen1 = json.loads(
                    (output_dir / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertIs(type(manifest_gen1["format"]), int)
                self.assertEqual(
                    manifest_gen1,
                    {
                        "format": 1,
                        "kind": "assets",
                        "region": server,
                        "client": version,
                        "revision": patch_gen1,
                    },
                )
                # Second successive extraction run with oversized battle DB table and new patch.
                run_cli("gen2", patch=patch_gen2, oversized=True)
                expected_manifest = {
                    "format": 1,
                    "kind": "assets",
                    "region": server,
                    "client": version,
                    "revision": patch_gen2,
                }
                manifest_gen2 = json.loads(
                    (output_dir / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertIs(type(manifest_gen2["format"]), int)
                self.assertEqual(manifest_gen2, expected_manifest)

                # Verify CLI invocations: --key-stdin for encrypted, no key for plain, never -k or secret in argv.
                records = [
                    json.loads(line)
                    for line in invocations_log.read_text(encoding="utf-8").splitlines()
                ]
                config = extract_assets.SERVERS[server]
                expected_per_run = len(config["encrypted"]) + len(config["plain"])
                self.assertEqual(len(records), expected_per_run * 2)
                for rec in records:
                    self.assertFalse(rec["used_k_flag"])
                    self.assertNotIn(self.b64_key, " ".join(rec["argv"]))
                    self.assertNotIn(self.raw_key.hex(), " ".join(rec["argv"]))
                    if rec["archive"] in config["encrypted"]:
                        self.assertTrue(rec["used_key_stdin"])
                        self.assertEqual(rec["stdin"], f"{self.b64_key}\n")
                    else:
                        self.assertFalse(rec["used_key_stdin"])
                        self.assertEqual(rec["stdin"], "")

                # Verify stale files were removed and unrelated file preserved.
                self.assertTrue((output_dir / "README.md").is_file())
                self.assertFalse((output_dir / "Excel/stale_removed.json").exists())
                self.assertFalse((output_dir / "ExcelDB/stale_removed.json").exists())
                self.assertFalse((output_dir / "LogicEffectDataDBSchema/stale_removed.json").exists())
                self.assertFalse((output_dir / "LogicEffectDataDBSchema/LogicEffect_PC_0.json").exists())

                # Verify same-named Excel (ZIP) and ExcelDB (DB) tables coexist with original filenames & latest gen2 data.
                excel_emoji = json.loads(
                    (output_dir / "Excel/characterdialogemojiexceltable.json").read_text(
                        encoding="utf-8"
                    )
                )
                exceldb_emoji = json.loads(
                    (output_dir / "ExcelDB/CharacterDialogEmojiExcel.json").read_text(
                        encoding="utf-8"
                    )
                )
                excel_gacha = json.loads(
                    (output_dir / "Excel/gachaselectpickupgroupexceltable.json").read_text(
                        encoding="utf-8"
                    )
                )
                exceldb_gacha = json.loads(
                    (output_dir / "ExcelDB/GachaSelectPickupGroupExcel.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    excel_emoji["data_list"],
                    [{"Source": "FlatData", "Gen": "gen2", "Rows": 91}],
                )
                self.assertEqual(
                    exceldb_emoji["data_list"],
                    [{"Source": "MX.Data.Excel", "Gen": "gen2", "Rows": 414}],
                )
                self.assertEqual(
                    excel_gacha["data_list"],
                    [{"Source": "FlatData", "Gen": "gen2", "Rows": 9}],
                )
                self.assertEqual(
                    exceldb_gacha["data_list"],
                    [{"Source": "MX.Data.Excel", "Gen": "gen2", "Rows": 218}],
                )

                # Archive unsplit outputs BEFORE splitting (matching update-server.yml order).
                archive_path = runner_temp / "assets.zip"
                unsplit_files = sorted(
                    p.relative_to(output_dir).as_posix()
                    for p in output_dir.rglob("*")
                    if p.is_file()
                )
                with zipfile.ZipFile(archive_path, "w") as zf:
                    for rel in unsplit_files:
                        zf.write(output_dir / rel, rel)

                with zipfile.ZipFile(archive_path) as zf:
                    archived = set(zf.namelist())
                    archived_manifest = json.loads(zf.read("manifest.json"))
                self.assertIn("manifest.json", archived)
                self.assertEqual(archived_manifest, expected_manifest)
                self.assertIn("Excel/characterdialogemojiexceltable.json", archived)
                self.assertIn("ExcelDB/CharacterDialogEmojiExcel.json", archived)
                self.assertIn("Excel/gachaselectpickupgroupexceltable.json", archived)
                self.assertIn("ExcelDB/GachaSelectPickupGroupExcel.json", archived)
                self.assertIn("LogicEffectDataDBSchema/LogicEffect_PC.json", archived)
                self.assertNotIn("LogicEffectDataDBSchema/LogicEffect_PC_0.json", archived)

                # Run untouched split_json.py with small synthetic threshold (1 MiB -> chunks <= 1 MiB).
                original_items = json.loads(
                    (output_dir / "LogicEffectDataDBSchema/LogicEffect_PC.json").read_text(
                        encoding="utf-8"
                    )
                )["data_list"]
                subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "split_json.py"),
                        "--root",
                        str(output_dir),
                        "--threshold-mib",
                        "1",
                        "--chunk-mib",
                        "1",
                    ],
                    check=True,
                )

                # Oversized battle table was split into chunks <= 1 MiB; original unsplit file removed.
                self.assertFalse((output_dir / "LogicEffectDataDBSchema/LogicEffect_PC.json").exists())
                parts = sorted(
                    (output_dir / "LogicEffectDataDBSchema").glob("LogicEffect_PC_*.json"),
                    key=lambda p: int(p.stem.rsplit("_", 1)[1]),
                )
                self.assertGreaterEqual(len(parts), 2)
                recombined = []
                for part in parts:
                    self.assertLessEqual(part.stat().st_size, 1024 * 1024)
                    recombined.extend(
                        json.loads(part.read_text(encoding="utf-8"))["data_list"]
                    )
                self.assertEqual(recombined, original_items)

                # Both same-named Excel and ExcelDB files and manifest.json survive split step untouched.
                self.assertEqual(
                    json.loads((output_dir / "manifest.json").read_text(encoding="utf-8")),
                    expected_manifest,
                )
                self.assertTrue((output_dir / "Excel/characterdialogemojiexceltable.json").is_file())
                self.assertTrue((output_dir / "ExcelDB/CharacterDialogEmojiExcel.json").is_file())
                self.assertTrue((output_dir / "Excel/gachaselectpickupgroupexceltable.json").is_file())
                self.assertTrue((output_dir / "ExcelDB/GachaSelectPickupGroupExcel.json").is_file())

    def test_extract_assets_requires_valid_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_argv = [
                "extract_assets.py",
                "--server",
                "japan",
                "--version",
                "1.76.490871",
                "--download-dir",
                str(root / "downloads"),
                "--output-dir",
                str(root / "data"),
                "--assets-dumper",
                str(root / "assets-dumper"),
                "--key-tool",
                str(root / "key-tool"),
            ]
            with (
                mock.patch.object(sys, "argv", base_argv),
                mock.patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(SystemExit) as ctx,
            ):
                extract_assets.main()
            self.assertNotEqual(ctx.exception.code, 0)

            with (
                mock.patch.object(sys, "argv", [*base_argv, "--patch", "bad/patch"]),
                self.assertRaises(ValueError),
            ):
                extract_assets.main()
            self.assertFalse((root / "data" / "manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
