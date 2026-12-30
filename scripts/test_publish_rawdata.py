#!/usr/bin/env python3

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish_rawdata  # noqa: E402

SAMPLE_FILES = (
    ("rawdata/ground/grid/stage_grid_01.bytes", b"grid-payload-01"), ("rawdata/ground/nodelayer/layer_01.bytes", b"nodelayer-payload-01"),
    ("rawdata/ground/stage/bytes/stage_01.bytes", b"stage-payload-01"), ("rawdata/rootmotion/unit_01.bytes", b"rootmotion-payload-01"),
    ("rawdata/proprootmotion/prop_01.bytes", b"proprootmotion-payload-01"), ("rawdata/260317.wlt", b"wlt-metadata-file"),
)
UNSAFE_EXTRA = {
    "extra_top": "stray.txt", "backslash": "rawdata/rootmotion/a\\b.bytes", "colon": "rawdata/rootmotion/a:b.bytes",
    "control": "rawdata/rootmotion/a\x01b.bytes", "del_char": "rawdata/rootmotion/a\x7fb.bytes",
}


def write_exec(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln] if path.exists() else []


def make_fake_gh(
    path: Path, log: Path, *, payload=None, view_exit=0, expected_token=None, capture="",
    releases=None, errors=None, dl_sources=None,
) -> None:
    rel_map = releases if releases is not None else {"*": payload or {"isDraft": False, "assets": [{"name": "assets.zip", "state": "uploaded"}]}}
    err_map = errors or ({ "*": (view_exit, "gh error") } if view_exit else {})
    dl_map = {k: str(v) for k, v in (dl_sources or {}).items()}
    write_exec(path, f"""#!{sys.executable}
import json, os, shutil, sys
from pathlib import Path
args, rels, errs, dls = sys.argv[1:], {json.dumps(rel_map)!r}, {json.dumps(err_map)!r}, {json.dumps(dl_map)!r}
rels, errs, dls = json.loads(rels), json.loads(errs), json.loads(dls)
open({str(log)!r}, "a").write(json.dumps({{"argv": args, "token_ok": os.environ.get("GH_TOKEN") == {expected_token!r}}}) + "\\n")
sub = args[:2]
if sub == ["release", "view"]:
    tag = args[2]
    if tag in errs or "*" in errs:
        rc, msg = errs.get(tag, errs.get("*"))
        sys.stderr.write(msg + "\\n")
        sys.exit(rc)
    if tag not in rels and "*" not in rels:
        sys.stderr.write("release not found\\n")
        sys.exit(1)
    sys.stdout.write(json.dumps(rels.get(tag, rels.get("*"))))
elif sub == ["release", "upload"]:
    if {str(capture)!r}:
        cap_dir = Path({str(capture)!r}) / args[2]
        cap_dir.mkdir(parents=True, exist_ok=True)
        for src in (a for a in args[3:] if not a.startswith("-")):
            shutil.copy2(src, cap_dir / Path(src).name)
elif sub == ["release", "download"]:
    name, dest = args[args.index("-p") + 1], Path(args[args.index("-D") + 1])
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dls[name], dest / name)
elif sub not in (["release", "create"], ["release", "edit"]):
    sys.exit(2)
""")


def make_fake_dumper(path: Path, log: Path, *, dl_mode="valid", x_mode="valid", omit="", empty="", dl_exit=0, x_exit=0) -> None:
    x_files = {} if x_mode in ("root_symlink", "missing_rawdata") else {
        r: ("" if empty and r.startswith(f"{empty}/") else d.decode())
        for r, d in SAMPLE_FILES if not (omit and r.startswith(f"{omit}/"))
    }
    if x_mode in UNSAFE_EXTRA:
        x_files[UNSAFE_EXTRA[x_mode]] = "x"
    write_exec(path, f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
sub, out = args[0], Path(args[args.index("-o") + 1])
open({str(log)!r}, "a").write(json.dumps({{"subcmd": sub, "argv": args, "stdin": sys.stdin.read(), "cwd": os.getcwd(), "has_gh_token": "GH_TOKEN" in os.environ, "has_github_token": "GITHUB_TOKEN" in os.environ}}) + "\\n")
if sub == "dl":
    if {dl_exit}:
        sys.exit({dl_exit})
    srv = args[args.index("-s") + 1]
    rels = {{"valid": ["TableBundles/TableCatalog.bytes" if srv == "japan" else "Catalog/TableBundles/TableCatalog.bytes"], "duplicate_catalog": ["TableBundles/TableCatalog.bytes", "Catalog/TableBundles/TableCatalog.bytes"], "symlink_catalog": ["real.bin"]}}.get({dl_mode!r}, [])
    for rel in rels:
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(b"cat")
    if {dl_mode!r} == "symlink_catalog":
        (out / "TableBundles").mkdir(parents=True, exist_ok=True)
        os.symlink(out / "real.bin", out / "TableBundles/TableCatalog.bytes")
elif sub == "x":
    if {x_exit}:
        sys.exit({x_exit})
    for rel, text in {x_files!r}.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(text.encode())
    if {x_mode!r} == "root_symlink":
        (out.parent / "real_rd").mkdir(parents=True, exist_ok=True)
        os.symlink(out.parent / "real_rd", out / "rawdata")
    elif {x_mode!r} == "symlink":
        os.symlink(out / "rawdata/260317.wlt", out / "rawdata/rootmotion/link.bytes")
    elif {x_mode!r} == "manifest_symlink":
        os.symlink(out / "rawdata/260317.wlt", out / "rawdata/manifest.json")
""")


class PublishRawdataTests(unittest.TestCase):
    def _setup(self, root: Path, *, gh_kw=None, d_kw=None, **kw) -> tuple[Path, Path, dict]:
        gh_log, dump_log = root / "gh.jsonl", root / "dumper.jsonl"
        make_fake_gh(root / "gh", gh_log, **(gh_kw or {}))
        make_fake_dumper(root / "assets-dumper", dump_log, **(d_kw or {}))
        args = dict(server="japan", version="1.76.490871", patch="r99_test", tag="japan-1.76.490871-r99_test", download_filter="TableBundles/{TableCatalog.bytes,*.zip}", assets_dumper=str(root / "assets-dumper"), gh=str(root / "gh"), **kw)
        return gh_log, dump_log, args

    def test_end_to_end_both_servers_relative_dumper_and_isolation(self) -> None:
        for server, version, patch, tag, flt, cat_rel, use_rel in (
            ("japan", "1.76.490871", "r99_abc", "japan-1.76.490871-r99_abc", "TableBundles/{TableCatalog.bytes,*.zip}", "TableBundles/TableCatalog.bytes", False),
            ("global", "1.96.484093", "1823", "global-1.96.484093-1823", "{Catalog/TableBundles/TableCatalog.bytes,{Preload,GameData}/TableBundles/*.zip}", "Catalog/TableBundles/TableCatalog.bytes", True),
        ):
            with self.subTest(server=server, relative=use_rel), tempfile.TemporaryDirectory() as tmp:
                root, tok, gh_tok = Path(tmp), "synth-gh-token-value", "synth-github-token-value"
                runner_temp, cap = root / "rt", root / "up"
                runner_temp.mkdir()
                gh_log, dump_log, _ = self._setup(root, gh_kw=dict(expected_token=tok, capture=cap))
                argv = ["--server", server, "--version", version, "--patch", patch, "--tag", tag, "--download-filter", flt, "--force", "false",
                        "--assets-dumper", "./assets-dumper" if use_rel else str(root / "assets-dumper"), "--gh", "./gh" if use_rel else str(root / "gh")]
                old_cwd = os.getcwd()
                try:
                    if use_rel:
                        os.chdir(root)
                    with mock.patch.dict(os.environ, {"GH_TOKEN": tok, "GITHUB_TOKEN": gh_tok, "RUNNER_TEMP": str(runner_temp)}), mock.patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(publish_rawdata.main(argv), 0)
                finally:
                    os.chdir(old_cwd)
                for raw in (gh_log.read_text(), dump_log.read_text()):
                    self.assertTrue(tok not in raw and gh_tok not in raw)
                view_call, up_call = read_jsonl(gh_log)
                up = up_call["argv"]
                self.assertEqual((view_call["argv"], view_call["token_ok"]), (["release", "view", tag, "--json", "assets,isDraft"], True))
                self.assertEqual((len(up), up[:3], [Path(p).name for p in up[3:4]], up[4:]), (5, ["release", "upload", tag], ["rawdata.zip"], ["--clobber"]))
                dl_call, x_call = read_jsonl(dump_log)
                for call in (dl_call, x_call):
                    self.assertFalse(call["has_gh_token"] or call["has_github_token"] or call["stdin"] or ({"-k", "--key", "--key-stdin"} & set(call["argv"])))
                    self.assertTrue(Path(call["cwd"]).resolve().is_relative_to(runner_temp.resolve()))
                dl_a, x_a = dl_call["argv"], x_call["argv"]
                dl_out = Path(dl_a[dl_a.index("-o") + 1])
                self.assertEqual((dl_call["subcmd"], dl_a[dl_a.index("-s") + 1], dl_a[dl_a.index("--version") + 1], dl_a[dl_a.index("--patch") + 1], dl_a[dl_a.index("-f") + 1]), ("dl", server, version, patch, flt))
                self.assertEqual((x_call["subcmd"], x_a[x_a.index("-s") + 1], Path(x_a[x_a.index("-i") + 1]), Path(x_a[x_a.index("--catalog") + 1])), ("x", server, dl_out, dl_out / cat_rel))
                with zipfile.ZipFile(cap / tag / "rawdata.zip") as zf:
                    names = zf.namelist()
                    self.assertIsNone(zf.testzip())
                    self.assertNotIn("manifest.json", names)
                    self.assertIn("rawdata/manifest.json", names)
                    manifest = json.loads(zf.read("rawdata/manifest.json"))
                    self.assertIs(type(manifest["format"]), int)
                    self.assertEqual(manifest, {"format": 1, "kind": "rawdata", "region": server, "client": version, "revision": patch})
                    self.assertEqual((names, zf.read("rawdata/260317.wlt")), (sorted(names), b"wlt-metadata-file"))
                    self.assertTrue(all(any(n.startswith(f"{fam}/") and n.endswith(".bytes") for n in names) for fam in publish_rawdata.REQUIRED_FAMILIES))
                    self.assertTrue(all((i.date_time, i.compress_type, i.external_attr) == ((1980, 1, 1, 0, 0, 0), zipfile.ZIP_DEFLATED, (stat.S_IFREG | 0o644) << 16) for i in zf.infolist()))
                self.assertEqual(list(runner_temp.iterdir()), [])

    def test_deterministic_zip_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, rev, mtime, mode in (("a", False, 1_700_000_000, 0o600), ("b", True, 1_760_123_456, 0o755)):
                for rel, data in (reversed(SAMPLE_FILES) if rev else SAMPLE_FILES):
                    p = root / name / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(data)
                    p.chmod(mode)
                    os.utime(p, (mtime, mtime))
            za, zb = root / "a.zip", root / "b.zip"
            self.assertEqual((publish_rawdata.build_rawdata_zip(root / "a", za), publish_rawdata.build_rawdata_zip(root / "b", zb)), (6, 6))
            ba, bb = za.read_bytes(), zb.read_bytes()
            self.assertEqual((ba, hashlib.sha256(ba).hexdigest()), (bb, hashlib.sha256(bb).hexdigest()))
            with zipfile.ZipFile(za) as zf:
                self.assertTrue(zf.testzip() is None and "rawdata/260317.wlt" in zf.namelist())
            captures = []
            for run in ("r1", "r2"):
                run_dir = root / run
                run_dir.mkdir()
                cap = run_dir / "cap"
                _, _, args = self._setup(run_dir, gh_kw=dict(capture=cap))
                with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(run_dir)}), mock.patch("sys.stdout", new_callable=io.StringIO):
                    self.assertTrue(publish_rawdata.publish_rawdata(**args))
                captures.append((cap / args["tag"] / "rawdata.zip").read_bytes())
            self.assertEqual(captures[0], captures[1])

    def test_idempotency_starter_force_draft_and_view_error(self) -> None:
        for label, payload, exit_code, force, expect_up, expect_err in (
            ("skip_uploaded", {"isDraft": False, "assets": [{"name": "rawdata.zip", "state": "uploaded"}]}, 0, False, False, False),
            ("recover_starter", {"isDraft": False, "assets": [{"name": "rawdata.zip", "state": "starter"}]}, 0, False, True, False),
            ("force_uploaded", {"isDraft": False, "assets": [{"name": "rawdata.zip", "state": "uploaded"}]}, 0, True, True, False),
            ("draft_abort", {"isDraft": True, "assets": []}, 0, False, False, True),
            ("draft_abort_forced", {"isDraft": True, "assets": [{"name": "rawdata.zip", "state": "uploaded"}]}, 0, True, False, True),
            ("view_error", {}, 1, False, False, True),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                gh_log, dump_log, args = self._setup(Path(tmp), gh_kw=dict(payload=payload, view_exit=exit_code), force=force)
                with mock.patch.dict(os.environ, {"RUNNER_TEMP": tmp}), mock.patch("sys.stdout", new_callable=io.StringIO):
                    if expect_err:
                        with self.assertRaises(RuntimeError):
                            publish_rawdata.publish_rawdata(**args)
                    else:
                        self.assertEqual(publish_rawdata.publish_rawdata(**args), expect_up)
                gh_calls = read_jsonl(gh_log)
                self.assertEqual((len(gh_calls), len(read_jsonl(dump_log)), gh_calls[0]["argv"][:2]), ((2, 2) if expect_up else (1, 0)) + (["release", "view"],))
                if expect_up:
                    up = gh_calls[1]["argv"]
                    self.assertEqual((len(up), up[:3], [Path(p).name for p in up[3:4]], up[4:]), (5, ["release", "upload", args["tag"]], ["rawdata.zip"], ["--clobber"]))

    def test_catalog_dumper_family_and_unsafe_tree_abort_without_upload(self) -> None:
        for label, d_kw, exc_type in (
            ("missing_catalog", dict(dl_mode="missing_catalog"), FileNotFoundError), ("duplicate_catalog", dict(dl_mode="duplicate_catalog"), ValueError),
            ("symlink_catalog", dict(dl_mode="symlink_catalog"), ValueError), ("dl_fail", dict(dl_exit=2), RuntimeError), ("x_fail", dict(x_exit=3), RuntimeError),
            *[(f"omit:{f}", dict(omit=f), ValueError) for f in publish_rawdata.REQUIRED_FAMILIES],
            *[(f"empty:{f}", dict(empty=f), ValueError) for f in publish_rawdata.REQUIRED_FAMILIES],
            ("unsafe:missing_rawdata", dict(x_mode="missing_rawdata"), FileNotFoundError),
            *[(f"unsafe:{m}", dict(x_mode=m), ValueError) for m in (*UNSAFE_EXTRA, "symlink", "root_symlink", "manifest_symlink")],
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                gh_log, _, args = self._setup(Path(tmp), d_kw=d_kw)
                with mock.patch.dict(os.environ, {"RUNNER_TEMP": tmp}), self.assertRaises(exc_type):
                    publish_rawdata.publish_rawdata(**args)
                self.assertEqual([c["argv"][:2] for c in read_jsonl(gh_log)], [["release", "view"]])

    def test_latest_release_sync_create_reuse_backfill_skip_force_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a_src, r_src, stale_a = root / "assets.zip", root / "rawdata.zip", root / "stale" / "assets.zip"
            a_src.write_bytes(b"real-assets-bytes")
            r_src.write_bytes(b"real-rawdata-bytes")
            stale_a.parent.mkdir()
            stale_a.write_bytes(b"stale-assets-bytes")
            a_dig, r_dig = publish_rawdata.file_digest(a_src), publish_rawdata.file_digest(r_src)
            v_tag, l_tag = "japan-1.76.490871-r99_test", "japan-latest"
            v_full = {"isDraft": False, "assets": [{"name": "assets.zip", "state": "uploaded", "digest": a_dig}, {"name": "rawdata.zip", "state": "uploaded", "digest": r_dig}]}
            l_synced = {"isDraft": False, "body": "* Version: 1.76.490871-r99_test", "assets": v_full["assets"]}

            # 1. Backfill missing latest release: downloads both from versioned tag, creates with --verify-tag --latest=false, uploads both.
            s1 = root / "s1"
            s1.mkdir()
            cap1 = s1 / "cap"
            gh_log, dump_log, args = self._setup(s1, gh_kw=dict(releases={v_tag: v_full}, dl_sources={"assets.zip": a_src, "rawdata.zip": r_src}, capture=cap1), latest_tag=l_tag, assets_zip=str(stale_a))
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(s1)}), mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertTrue(publish_rawdata.publish_rawdata(**args))
            self.assertEqual(read_jsonl(dump_log), [])
            cmds = [c["argv"] for c in read_jsonl(gh_log)]
            self.assertEqual([c[:2] for c in cmds], [["release", "view"], ["release", "view"], ["release", "download"], ["release", "download"], ["release", "create"], ["release", "upload"]])
            self.assertEqual(cmds[4], ["release", "create", l_tag, "--verify-tag", "--latest=false", "--title", "japan latest", "--notes", "* Version: 1.76.490871-r99_test"])
            self.assertEqual((cmds[5][:3], sorted(Path(p).name for p in cmds[5][3:-1]), cmds[5][-1]), (["release", "upload", l_tag], ["assets.zip", "rawdata.zip"], "--clobber"))
            self.assertEqual((cap1 / l_tag / "assets.zip").read_bytes(), b"real-assets-bytes")

            # 2. Already synced -> skips with only 2 view calls.
            s2 = root / "s2"
            s2.mkdir()
            gh_log, dump_log, args = self._setup(s2, gh_kw=dict(releases={v_tag: v_full, l_tag: l_synced}), latest_tag=l_tag, assets_zip=str(a_src))
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(s2)}), mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertFalse(publish_rawdata.publish_rawdata(**args))
            self.assertEqual(([c["argv"][:2] for c in read_jsonl(gh_log)], read_jsonl(dump_log)), ([["release", "view"], ["release", "view"]], []))

            # 3. New release (or force on synced latest) with matching local assets.zip -> reuses both local files without gh release download.
            for label, v_rel, l_rel, force_flag, expect_ops in (
                ("new", {"isDraft": False, "assets": [{"name": "assets.zip", "state": "uploaded", "digest": a_dig}]},
                 {"isDraft": False, "body": "* Version: old", "assets": []}, False,
                 [["release", "view"], ["release", "upload"], ["release", "view"], ["release", "edit"], ["release", "upload"]]),
                ("force_synced", v_full, l_synced, True,
                 [["release", "view"], ["release", "upload"], ["release", "view"], ["release", "upload"]]),
            ):
                with self.subTest(case=label):
                    s3 = root / f"s3_{label}"
                    s3.mkdir()
                    gh_log, _, args = self._setup(s3, gh_kw=dict(releases={v_tag: v_rel, l_tag: l_rel}), latest_tag=l_tag, assets_zip=str(a_src), force=force_flag)
                    with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(s3)}), mock.patch("sys.stdout", new_callable=io.StringIO):
                        self.assertTrue(publish_rawdata.publish_rawdata(**args))
                    cmds = [c["argv"] for c in read_jsonl(gh_log)]
                    self.assertEqual([c[:2] for c in cmds], expect_ops)
                    self.assertEqual(sorted(Path(p).name for p in cmds[-1][3:-1]), ["assets.zip", "rawdata.zip"])
                    if label == "new":
                        self.assertEqual(cmds[3], ["release", "edit", l_tag, "--draft=false", "--latest=false", "--title", "japan latest", "--notes", "* Version: 1.76.490871-r99_test"])

            # 4. Non-404 error on latest view or missing assets.zip digest on versioned tag -> aborts without create/upload.
            for label, gh_kw in (
                ("api_error", dict(releases={v_tag: v_full}, errors={l_tag: (1, "HTTP 500 internal error")})),
                ("missing_assets_digest", dict(releases={v_tag: {"isDraft": False, "assets": [{"name": "rawdata.zip", "state": "uploaded", "digest": r_dig}]}})),
            ):
                with self.subTest(case=label):
                    se = root / label
                    se.mkdir()
                    gh_log, _, args = self._setup(se, gh_kw=gh_kw, latest_tag=l_tag)
                    with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(se)}), mock.patch("sys.stdout", new_callable=io.StringIO), self.assertRaises(RuntimeError):
                        publish_rawdata.publish_rawdata(**args)
                    self.assertTrue(all(c["argv"][:2] == ["release", "view"] for c in read_jsonl(gh_log)))


if __name__ == "__main__":
    unittest.main()
