#!/usr/bin/env python3

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

import release_manifest

SERVERS = ("japan", "global")
ASSETS_NAME = "assets.zip"
ASSET_NAME = "rawdata.zip"
CATALOG_NAME = "TableCatalog.bytes"
REQUIRED_FAMILIES = ("rawdata/ground/grid", "rawdata/ground/nodelayer", "rawdata/ground/stage/bytes", "rawdata/rootmotion", "rawdata/proprootmotion")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BAD_CHAR_RE = re.compile(r"[/\\:\x00-\x1f\x7f-\x9f]")
STRIPPED_ENV = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_API_TOKEN"})
ZIP_TIME = (1980, 1, 1, 0, 0, 0)
ZIP_ATTR = (stat.S_IFREG | 0o644) << 16


def parse_bool(value: str) -> bool:
    if (normalized := value.strip().lower()) in ("true", "false"):
        return normalized == "true"
    raise argparse.ArgumentTypeError(f"expected 'true' or 'false', got {value!r}")


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def run_cmd(cmd: list[str], **kwargs) -> bytes:
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, **kwargs)
    except OSError as exc:
        raise RuntimeError(f"{cmd[0]} failed to start: {exc.strerror or type(exc).__name__}") from None
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        for key in STRIPPED_ENV:
            if secret := os.environ.get(key):
                err = err.replace(secret, "[REDACTED]")
        raise RuntimeError(f"{cmd[0]} exited {res.returncode}" + (f": {err[:500]}" if err else ""))
    return res.stdout


def view_release(gh_cmd: str, tag: str, fields: str, *, allow_missing: bool = False) -> dict | None:
    try:
        rel = json.loads(run_cmd([gh_cmd, "release", "view", tag, "--json", fields]))
    except RuntimeError as exc:
        if allow_missing and "release not found" in str(exc).lower():
            return None
        raise
    if not isinstance(rel, dict) or not isinstance(rel.get("isDraft"), bool) or not isinstance(rel.get("assets"), list) or not all(isinstance(a, dict) for a in rel["assets"]):
        raise ValueError("invalid gh release view payload")
    return rel


def uploaded_digest(release: dict, name: str) -> str | None:
    matches = [a for a in release["assets"] if a.get("name") == name]
    if not matches or not all(a.get("state") == "uploaded" for a in matches):
        return None
    digests = {a.get("digest") for a in matches}
    d = next(iter(digests))
    return d if len(digests) == 1 and isinstance(d, str) and d.startswith("sha256:") and len(d) > 7 else None


def sync_latest_release(
    gh_cmd: str, *, server: str, version: str, patch: str, tag: str, latest_tag: str,
    version_rel: dict, force: bool, local_assets: dict[str, Path], runner_temp: str | None,
) -> bool:
    want = {
        n: file_digest(local_assets[n]) if n == ASSET_NAME and n in local_assets else uploaded_digest(version_rel, n)
        for n in (ASSETS_NAME, ASSET_NAME)
    }
    if any(not d for d in want.values()):
        raise RuntimeError(f"release {tag!r} is missing uploaded assets with sha256 digest")
    latest_rel = view_release(gh_cmd, latest_tag, "assets,isDraft,body", allow_missing=True)
    title, notes = f"{server} latest", f"* Version: {version}-{patch}"
    to_upload = [n for n in (ASSETS_NAME, ASSET_NAME) if latest_rel is None or force or uploaded_digest(latest_rel, n) != want[n]]
    needs_meta = latest_rel is None or latest_rel["isDraft"] or (latest_rel.get("body") or "").strip() != notes
    if not to_upload and not needs_meta:
        print(f"{latest_tag} is already synced with {tag}; skipping", flush=True)
        return False
    with tempfile.TemporaryDirectory(prefix="latest-sync-", dir=runner_temp) as tmp:
        sync_dir, upload_paths = Path(tmp), []
        for name in to_upload:
            cand = local_assets.get(name)
            if cand and cand.is_file() and cand.name == name and file_digest(cand) == want[name]:
                upload_paths.append(cand)
            else:
                run_cmd([gh_cmd, "release", "download", tag, "-p", name, "-D", str(sync_dir), "--clobber"])
                dl = sync_dir / name
                if not dl.is_file() or file_digest(dl) != want[name]:
                    raise RuntimeError(f"downloaded {name} from {tag!r} did not match expected digest")
                upload_paths.append(dl)
        if latest_rel is None:
            run_cmd([gh_cmd, "release", "create", latest_tag, "--verify-tag", "--latest=false", "--title", title, "--notes", notes])
        elif needs_meta:
            run_cmd([gh_cmd, "release", "edit", latest_tag, "--draft=false", "--latest=false", "--title", title, "--notes", notes])
        if upload_paths:
            run_cmd([gh_cmd, "release", "upload", latest_tag, *(str(p) for p in upload_paths), "--clobber"])
    print(f"Synced {latest_tag} with {tag}", flush=True)
    return True


def build_rawdata_zip(extract_dir: Path, output_zip: Path) -> int:
    top, rawdata_root = os.listdir(extract_dir), extract_dir / "rawdata"
    if top != ["rawdata"] or not stat.S_ISDIR(os.lstat(rawdata_root).st_mode):
        raise ValueError(f"extract dir must contain only regular rawdata/, got {sorted(top)!r}")
    entries: list[tuple[str, Path, int]] = []
    for root, dirs, files in os.walk(rawdata_root):
        rel_dir = Path(root).relative_to(extract_dir).as_posix()
        for is_dir, names in ((True, dirs), (False, files)):
            for name in names:
                rel, src = f"{rel_dir}/{name}", Path(root) / name
                name.encode("utf-8")
                if BAD_CHAR_RE.search(name):
                    raise ValueError(f"invalid path component in {rel!r}")
                st = os.lstat(src)
                if not (stat.S_ISDIR if is_dir else stat.S_ISREG)(st.st_mode):
                    raise ValueError(f"disallowed symlink or non-regular entry: {rel!r}")
                if not is_dir:
                    entries.append((rel, src, st.st_size))
    missing = [f for f in REQUIRED_FAMILIES if not any(
        r.startswith(f"{f}/") and r.endswith(".bytes") and sz > 0 for r, _, sz in entries)]
    if missing:
        raise ValueError("missing non-empty .bytes in: " + ", ".join(missing))

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_zip.with_name(f".{output_zip.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for arcname, src, _ in sorted(entries):
                info = zipfile.ZipInfo(arcname, date_time=ZIP_TIME)
                info.compress_type, info.create_system, info.external_attr = zipfile.ZIP_DEFLATED, 3, ZIP_ATTR
                zf.writestr(info, src.read_bytes(), compresslevel=6)
        with zipfile.ZipFile(tmp_path) as zf:
            if bad := zf.testzip():
                raise RuntimeError(f"rawdata.zip CRC check failed at {bad!r}")
        tmp_path.replace(output_zip)
        return len(entries)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def publish_rawdata(
    *, server: str, version: str, patch: str, tag: str, download_filter: str, assets_dumper: str,
    gh: str = "gh", force: bool = False, latest_tag: str = "", assets_zip: str = "",
) -> bool:
    if server not in SERVERS or not download_filter or "\x00" in download_filter:
        raise ValueError("invalid server or download_filter")
    if any(not ID_RE.fullmatch(v) for v in (version, patch, tag)) or (latest_tag and not ID_RE.fullmatch(latest_tag)):
        raise ValueError("invalid version, patch, or tag")
    gh_cmd, dumper = (str(Path(c).resolve()) if os.sep in c or (os.altsep and os.altsep in c) else c for c in (gh, assets_dumper))
    local_assets = {ASSETS_NAME: Path(assets_zip).resolve()} if assets_zip else {}
    release = view_release(gh_cmd, tag, "assets,isDraft")
    assert release is not None
    if release["isDraft"]:
        raise RuntimeError(f"release {tag!r} is a draft; refusing to publish {ASSET_NAME}")
    runner_temp = os.environ.get("RUNNER_TEMP", "").strip() or None
    matches = [a for a in release["assets"] if a.get("name") == ASSET_NAME]
    raw_uploaded = bool(matches) and all(a.get("state") == "uploaded" for a in matches)
    if raw_uploaded and not force:
        print(f"{ASSET_NAME} is already uploaded on release {tag}; skipping", flush=True)
        return bool(latest_tag) and sync_latest_release(
            gh_cmd, server=server, version=version, patch=patch, tag=tag, latest_tag=latest_tag,
            version_rel=release, force=force, local_assets=local_assets, runner_temp=runner_temp)

    dumper_env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    with tempfile.TemporaryDirectory(prefix="rawdata-", dir=runner_temp) as tmp:
        work = Path(tmp)
        dl_dir, out_dir, archive = work / "downloads", work / "extracted", work / ASSET_NAME
        dl_dir.mkdir()
        out_dir.mkdir()
        run_cmd([dumper, "dl", "-c", "16", "-s", server, "--version", version, "--patch", patch, "-o", str(dl_dir), "-f", download_filter], cwd=work, env=dumper_env)
        cats = [Path(r) / CATALOG_NAME for r, d, f in os.walk(dl_dir) if CATALOG_NAME in d or CATALOG_NAME in f]
        if len(cats) != 1 or not stat.S_ISREG(os.lstat(cats[0]).st_mode):
            raise (FileNotFoundError if not cats else ValueError)(f"expected 1 regular {CATALOG_NAME}, found {len(cats)}")
        run_cmd([dumper, "x", "-s", server, "-i", str(dl_dir), "-o", str(out_dir), "--catalog", str(cats[0])], cwd=work, env=dumper_env)
        release_manifest.write_manifest(out_dir / "rawdata", kind="rawdata", region=server, client=version, revision=patch)
        count = build_rawdata_zip(out_dir, archive)
        run_cmd([gh_cmd, "release", "upload", tag, str(archive), "--clobber"])
        print(f"Uploaded {ASSET_NAME} ({count} files) to release {tag}", flush=True)
        if latest_tag:
            local_assets[ASSET_NAME] = archive
            sync_latest_release(gh_cmd, server=server, version=version, patch=patch, tag=tag, latest_tag=latest_tag,
                                version_rel=release, force=force, local_assets=local_assets, runner_temp=runner_temp)
        return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build and upload rawdata.zip to a GitHub Release")
    p.add_argument("--server", choices=SERVERS, required=True)
    for flag in ("--version", "--patch", "--tag", "--download-filter", "--assets-dumper"):
        p.add_argument(flag, required=True)
    p.add_argument("--gh", default="gh")
    p.add_argument("--force", type=parse_bool, default=False)
    p.add_argument("--latest-tag", default="")
    p.add_argument("--assets-zip", default="")
    publish_rawdata(**vars(p.parse_args(argv)))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
