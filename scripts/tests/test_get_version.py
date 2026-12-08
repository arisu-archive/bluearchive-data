import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "get_version.sh"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _parse_github_output(path: Path) -> dict[str, str]:
    outputs: dict[str, str] = {}
    if not path.exists():
        return outputs
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
    return outputs


class GetVersionScriptTest(unittest.TestCase):
    def _run_script(
        self,
        *,
        server: str = "global",
        server_version: str,
        server_version_without_patch: str | None = None,
        current_file_content: str | None = None,
        expected_client_version: str = "",
        force_update: str = "false",
        release_exists: bool = False,
        gh_error: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str]]:
        if server_version_without_patch is None:
            server_version_without_patch = server_version.split("-", 1)[0]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            work_dir = tmp_path / "work"
            bin_dir.mkdir()
            work_dir.mkdir()

            if current_file_content is not None:
                (work_dir / f"{server}.txt").write_text(
                    current_file_content, encoding="utf-8"
                )

            gh_log = tmp_path / "gh_calls.log"
            github_output = tmp_path / "github_output.txt"
            github_output.write_text("", encoding="utf-8")

            dumper_script = textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                for arg in "$@"; do
                  if [[ "$arg" == "--without-patch" ]]; then
                    printf '%s\\n' {server_version_without_patch!r}
                    exit 0
                  fi
                done
                printf '%s\\n' {server_version!r}
                """
            )
            _write_executable(bin_dir / "assets-dumper", dumper_script)

            if gh_error is not None:
                gh_body = (
                    f"printf '%s\\n' {gh_error!r} >&2\n"
                    "exit 1\n"
                )
            elif release_exists:
                gh_body = 'printf \'{"tagName":"stub"}\\n\'\nexit 0\n'
            else:
                gh_body = "printf 'release not found\\n' >&2\nexit 1\n"

            gh_script = textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                printf '%s\\n' "$*" >> {str(gh_log)!r}
                """
            ) + gh_body
            _write_executable(bin_dir / "gh", gh_script)

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "RUNNER_TEMP": str(tmp_path),
                "GITHUB_OUTPUT": str(github_output),
                "GITHUB_REPOSITORY": "arisu-archive/bluearchive-data",
                "SERVER": server,
                "FORCE_UPDATE": force_update,
                "EXPECTED_CLIENT_VERSION": expected_client_version,
            }

            result = subprocess.run(
                ["bash", str(SCRIPT_PATH)],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            outputs = _parse_github_output(github_output)
            gh_calls = (
                gh_log.read_text(encoding="utf-8").splitlines()
                if gh_log.exists()
                else []
            )
            return result, outputs, gh_calls

    def test_expected_client_version_mismatch_exits_nonzero(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="1.96.474931-1798",
            current_file_content="1.96.474931-1792",
            expected_client_version="1.96.484093",
            force_update="false",
        )
        self.assertEqual(result.returncode, 1, msg=result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("skip", outputs)

    def test_expected_client_version_mismatch_fails_even_with_force_update(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="1.96.474931-1798",
            current_file_content="1.96.474931-1792",
            expected_client_version="1.96.484093",
            force_update="true",
        )
        self.assertEqual(result.returncode, 1, msg=result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("skip", outputs)

    def test_new_client_version_without_expectation_skips_for_release_chain(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="global",
            server_version="1.96.484093-1811",
            current_file_content="1.96.474931-1798",
            expected_client_version="",
            force_update="false",
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "true")
        self.assertEqual(outputs.get("version"), "1.96.484093-1811")
        self.assertEqual(outputs.get("version_without_patch"), "1.96.484093")
        self.assertIn(
            "::notice::new client version 1.96.484093 is left to the release chain",
            result.stdout,
        )
        self.assertEqual(gh_calls, [])

    def test_same_client_new_resource_suffix_proceeds(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="global",
            server_version="1.96.484093-1812",
            current_file_content="1.96.484093-1811",
            expected_client_version="",
            force_update="false",
            release_exists=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "false")
        self.assertEqual(outputs.get("version"), "1.96.484093-1812")
        self.assertEqual(outputs.get("version_without_patch"), "1.96.484093")
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("global-1.96.484093-1812", gh_calls[0])

    def test_existing_release_skips(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="global",
            server_version="1.96.484093-1811",
            current_file_content="1.96.474931-1798",
            expected_client_version="1.96.484093",
            force_update="false",
            release_exists=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "true")
        self.assertEqual(outputs.get("version"), "1.96.484093-1811")
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("global-1.96.484093-1811", gh_calls[0])

    def test_matching_expected_client_version_proceeds_when_release_missing(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="japan",
            server_version="1.75.479435-r98_m81s8lujoe758v7hx7q3",
            current_file_content="1.74.471552-r97_smye2hsci0j2dhmvotor",
            expected_client_version="1.75.479435",
            force_update="false",
            release_exists=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "false")
        self.assertEqual(
            outputs.get("version"), "1.75.479435-r98_m81s8lujoe758v7hx7q3"
        )
        self.assertEqual(outputs.get("version_without_patch"), "1.75.479435")
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("japan-1.75.479435-r98_m81s8lujoe758v7hx7q3", gh_calls[0])

    def test_force_update_overrides_client_change_and_existing_release(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="global",
            server_version="1.96.484093-1811",
            current_file_content="1.96.474931-1798",
            expected_client_version="",
            force_update="true",
            release_exists=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "false")
        self.assertEqual(gh_calls, [])

    def test_same_version_as_current_skips(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="1.96.484093-1811",
            current_file_content="1.96.484093-1811",
            expected_client_version="",
            force_update="false",
            release_exists=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "true")

    def test_invalid_error_522_body_exits_nonzero(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="error code: 522",
            current_file_content="1.96.484093-1811",
        )
        self.assertEqual(result.returncode, 1, msg=result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("skip", outputs)

    def test_gh_unexpected_error_fails_closed(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="1.96.484093-1812",
            current_file_content="1.96.484093-1811",
            gh_error="HTTP 500: Internal Server Error",
        )
        self.assertEqual(result.returncode, 1, msg=result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("skip", outputs)

    def test_empty_version_with_expectation_exits_nonzero(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="",
            expected_client_version="1.96.484093",
        )
        self.assertEqual(result.returncode, 1, msg=result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("skip", outputs)

    def test_empty_version_without_expectation_skips(self) -> None:
        result, outputs, _ = self._run_script(
            server="global",
            server_version="",
            expected_client_version="",
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "true")

    def test_client_part_uses_text_before_first_hyphen(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="japan",
            server_version="1.75.479435-r98-hotfix",
            current_file_content="1.75.479435-r98_prev",
            expected_client_version="1.75.479435",
            force_update="false",
            release_exists=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "false")
        self.assertEqual(outputs.get("version"), "1.75.479435-r98-hotfix")
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("japan-1.75.479435-r98-hotfix", gh_calls[0])

    def test_cron_existing_release_skips(self) -> None:
        result, outputs, gh_calls = self._run_script(
            server="global",
            server_version="1.96.484093-1812",
            current_file_content="1.96.484093-1811",
            expected_client_version="",
            force_update="false",
            release_exists=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertEqual(outputs.get("skip"), "true")
        self.assertEqual(outputs.get("version"), "1.96.484093-1812")
        self.assertEqual(len(gh_calls), 1)
        self.assertIn("global-1.96.484093-1812", gh_calls[0])


if __name__ == "__main__":
    unittest.main()
