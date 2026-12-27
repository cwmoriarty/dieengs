#!/usr/bin/env python3
"""Fast, cryptographically verified FreeBSD binary Python package extractor.

Downloads and verifies FreeBSD's signed packagesite.pkg once (~2s, ~15 MB RAM)
instead of running nested `pkg update` (which builds a 100+ MB SQLite index and
can stall for 5+ minutes inside a pkg post-install hook).

Verifies:
  1. SHA-256 fingerprint of packagesite.yaml.pub against /usr/share/keys/pkg/trusted/*
     (plus the official FreeBSD pkg.freebsd.org fingerprint).
  2. RSA-SHA256 signature of packagesite.yaml via `openssl dgst -sha256 -verify`.
  3. Exact SHA-256 `sum` of every downloaded .pkg archive before extraction.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

FREEBSD_DEFAULT_FP = "b0170035af3acc5f3f3ae1859dc717101b4e6c1d0a794ad554928ca0cbb2f438"
_FP_RE = re.compile(r'fingerprint\s*:\s*"([0-9a-fA-F]{64})"')
_FLAVOR_RE = re.compile(r"^py(3\d+)-pydantic-core$")
_PKG_META_FILES = {"+MANIFEST", "+COMPACT_MANIFEST"}
_PKG_ZBASE32 = "ybndrfg8ejkmcpqxot1uwisza345h769"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _encode_pkg_zbase32(digest: bytes) -> str:
    """Encode digest bytes using FreeBSD pkg's LSB-first z-base-32 format."""
    val = int.from_bytes(digest, "little")
    out_len = (len(digest) * 8 + 4) // 5
    return "".join(_PKG_ZBASE32[(val >> (5 * i)) & 31] for i in range(out_len))


def compute_pkg_checksum(pkg_file: Path, expected_sum: str) -> tuple[str, str]:
    """Compute matching FreeBSD pkg 1.x/2.x checksum for pkg_file.

    Supports:
      - Legacy 64-char hex SHA-256 (FreeBSD 14 / pkg 1.x)
      - ``1$<hex>``   SHA-256 hex
      - ``2$<zbase32>`` BLAKE2b-512 LSB z-base-32 (FreeBSD 15 / pkg 2.x default)
      - ``3$<zbase32>`` SHA-256 LSB z-base-32
      - ``4$<zbase32>`` BLAKE2s-256 LSB z-base-32
    """
    norm_expected = expected_sum.strip().lower()
    if "$" in norm_expected:
        scheme, _ = norm_expected.split("$", 1)
    elif _HEX64_RE.match(norm_expected):
        scheme = ""
    else:
        raise RuntimeError(f"Unsupported FreeBSD package checksum format: {expected_sum!r}")

    if scheme in ("", "1", "3"):
        hasher: Any = hashlib.sha256()
    elif scheme == "2":
        hasher = hashlib.blake2b(digest_size=64)
    elif scheme == "4":
        hasher = hashlib.blake2s(digest_size=32)
    else:
        raise RuntimeError(f"Unsupported FreeBSD package checksum scheme '{scheme}$'")

    with pkg_file.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)

    if scheme == "":
        actual = hasher.hexdigest().lower()
    elif scheme == "1":
        actual = f"1${hasher.hexdigest().lower()}"
    else:
        actual = f"{scheme}${_encode_pkg_zbase32(hasher.digest())}"
    return actual, norm_expected


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required system tool '{name}' was not found in PATH.")
    return path


def load_trusted_fingerprints(keys_dir: Path = Path("/usr/share/keys/pkg/trusted")) -> set[str]:
    fps = {FREEBSD_DEFAULT_FP}
    if keys_dir.is_dir():
        for entry in keys_dir.iterdir():
            if not entry.is_file():
                continue
            try:
                text = entry.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for match in _FP_RE.finditer(text):
                fps.add(match.group(1).lower())
    return fps


def download_file(url: str, dest: Path) -> None:
    if not url.startswith("https://"):
        raise RuntimeError(f"Refusing non-HTTPS package URL: {url}")
    fetch_bin = shutil.which("fetch")
    if fetch_bin:
        subprocess.check_call([fetch_bin, "-q", "-o", str(dest), url])  # nosec B603
        return
    req = urllib.request.Request(url, headers={"User-Agent": "dieengs-opnsense-installer/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:  # nosec B310
        shutil.copyfileobj(resp, out)


def _run_tar_extract(tar_bin: str, archive: Path, dest_dir: Path) -> None:
    proc = subprocess.run(  # nosec B603
        [tar_bin, "-xf", str(archive), "-C", str(dest_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"tar extraction failed for {archive.name}: {proc.stderr.strip()}")


def verify_and_extract_catalog(
    pkg_archive: Path,
    work_dir: Path,
    *,
    trusted_fps: set[str],
) -> Path:
    """Extract packagesite.pkg and verify its FreeBSD RSA fingerprint signature."""
    tar_bin = _require_tool("tar")
    openssl_bin = _require_tool("openssl")

    cat_dir = work_dir / "catalog"
    if cat_dir.exists():
        shutil.rmtree(cat_dir)
    cat_dir.mkdir(parents=True, exist_ok=True)
    _run_tar_extract(tar_bin, pkg_archive, cat_dir)

    yaml_path = cat_dir / "packagesite.yaml"
    pub_path = cat_dir / "packagesite.yaml.pub"
    sig_path = cat_dir / "packagesite.yaml.sig"
    if not (yaml_path.is_file() and pub_path.is_file() and sig_path.is_file()):
        raise RuntimeError("packagesite.pkg is missing signature files; refusing unsigned catalog.")

    pub_bytes = pub_path.read_bytes()
    pub_fp = hashlib.sha256(pub_bytes).hexdigest().lower()
    if pub_fp not in trusted_fps:
        raise RuntimeError(f"Untrusted FreeBSD repository key fingerprint: {pub_fp}")

    yaml_bytes = yaml_path.read_bytes()
    digest_hex = hashlib.sha256(yaml_bytes).hexdigest().encode("ascii")
    digest_file = cat_dir / "yaml.sha256hex"
    digest_file.write_bytes(digest_hex)

    # FreeBSD pkg signs the lowercase hex SHA-256 digest of packagesite.yaml.
    verified = False
    for target in (digest_file, yaml_path):
        proc = subprocess.run(  # nosec B603
            [
                openssl_bin,
                "dgst",
                "-sha256",
                "-verify",
                str(pub_path),
                "-signature",
                str(sig_path),
                str(target),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            verified = True
            break
    if not verified:
        raise RuntimeError("Cryptographic signature verification of FreeBSD packagesite.yaml failed.")
    return yaml_path


def ensure_verified_catalog(
    abi: str,
    branch: str,
    cache_dir: Path,
    *,
    extra_fps: set[str] | None = None,
) -> Path:
    branch_dir = cache_dir / branch
    yaml_cached = branch_dir / "catalog" / "packagesite.yaml"
    if yaml_cached.is_file():
        return yaml_cached
    branch_dir.mkdir(parents=True, exist_ok=True)
    ps_archive = branch_dir / "packagesite.pkg"
    url = f"https://pkg.freebsd.org/{abi}/{branch}/packagesite.pkg"
    download_file(url, ps_archive)
    trusted = load_trusted_fingerprints()
    if extra_fps:
        trusted |= {fp.lower() for fp in extra_fps if fp}
    return verify_and_extract_catalog(ps_archive, branch_dir, trusted_fps=trusted)


def detect_available_flavors(yaml_path: Path) -> list[str]:
    """Return sorted list of Python flavor digits (e.g. ['312']) with pydantic-core binaries."""
    flavors: set[str] = set()
    with yaml_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if "pydantic-core" not in line:
                continue
            obj = json.loads(line)
            match = _FLAVOR_RE.match(obj.get("name", ""))
            if match:
                flavors.add(match.group(1))
    return sorted(flavors, key=lambda d: int(d), reverse=True)


def index_packages(yaml_path: Path, names: set[str]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    with yaml_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if '"name":"' not in line:
                continue
            if not any(f'"name":"{n}"' in line for n in names):
                continue
            obj = json.loads(line)
            pkg_name = obj.get("name")
            if pkg_name in names:
                found[pkg_name] = obj
                if len(found) == len(names):
                    break
    return found


def _download_verified_pkg(abi: str, branch: str, entry: dict[str, Any], dest_dir: Path) -> Path:
    pkg_name = entry["name"]
    repopath = entry["repopath"]
    expected_sum = str(entry["sum"]).strip().lower()
    pkg_file = dest_dir / f"{pkg_name}.pkg"
    url = f"https://pkg.freebsd.org/{abi}/{branch}/{repopath}"
    download_file(url, pkg_file)

    actual_sum, norm_expected = compute_pkg_checksum(pkg_file, expected_sum)
    if actual_sum != norm_expected:
        raise RuntimeError(
            f"Checksum mismatch for {pkg_name}: expected {norm_expected}, got {actual_sum}"
        )
    return pkg_file


def _copy_tree_entry(src: Path, dst: Path) -> None:
    if src.is_symlink():
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        os.symlink(os.readlink(src), dst)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        if dst.is_symlink():
            dst.unlink()
        shutil.copy2(src, dst)


def install_private_runtime(
    *,
    abi: str,
    branch: str,
    cache_dir: Path,
    pkg_name: str,
    runtime_dir: Path,
    extra_fps: set[str] | None = None,
) -> str:
    """Download a verified FreeBSD python3XX package into an isolated private directory."""
    tar_bin = _require_tool("tar")
    yaml_path = ensure_verified_catalog(abi, branch, cache_dir, extra_fps=extra_fps)
    catalog = index_packages(yaml_path, {pkg_name})
    if pkg_name not in catalog:
        raise RuntimeError(f"Runtime package '{pkg_name}' was not found in {abi}/{branch}.")

    entry = catalog[pkg_name]
    with tempfile.TemporaryDirectory(dir=cache_dir) as tmp_dl:
        dl_dir = Path(tmp_dl)
        pkg_file = _download_verified_pkg(abi, branch, entry, dl_dir)
        stage_dir = dl_dir / "runtime-stage"
        stage_dir.mkdir(parents=True, exist_ok=True)
        _run_tar_extract(tar_bin, pkg_file, stage_dir)
        for meta in _PKG_META_FILES:
            meta_file = stage_dir / meta
            if meta_file.exists():
                meta_file.unlink()
        if runtime_dir.exists():
            shutil.rmtree(runtime_dir)
        shutil.move(str(stage_dir), str(runtime_dir))
    return f"{pkg_name}-{entry['version']}"


def fetch_and_extract_packages(
    *,
    abi: str,
    branch: str,
    cache_dir: Path,
    py_mm: str,
    target_site: Path,
    required_groups: list[list[str]],
    optional_groups: list[list[str]],
    extra_fps: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Fetch verified FreeBSD packages and extract site-packages into target_site."""
    tar_bin = _require_tool("tar")
    yaml_path = ensure_verified_catalog(abi, branch, cache_dir, extra_fps=extra_fps)
    all_candidates = {name for grp in (required_groups + optional_groups) for name in grp}
    catalog = index_packages(yaml_path, all_candidates)

    to_install: list[dict[str, Any]] = []
    missing_req: list[str] = []
    for grp in required_groups:
        picked = next((catalog[n] for n in grp if n in catalog), None)
        if picked is None:
            missing_req.append("/".join(grp))
        else:
            to_install.append(picked)

    if missing_req:
        raise RuntimeError(f"Missing required FreeBSD package(s) in {abi}/{branch}: {', '.join(missing_req)}")

    for grp in optional_groups:
        picked = next((catalog[n] for n in grp if n in catalog), None)
        if picked is not None:
            to_install.append(picked)

    installed: list[str] = []
    target_site.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_dir) as tmp_dl:
        dl_dir = Path(tmp_dl)
        for entry in to_install:
            pkg_name = entry["name"]
            pkg_file = _download_verified_pkg(abi, branch, entry, dl_dir)
            ext_dir = dl_dir / f"ext-{pkg_name}"
            ext_dir.mkdir(parents=True, exist_ok=True)
            _run_tar_extract(tar_bin, pkg_file, ext_dir)
            src_site = ext_dir / "usr" / "local" / "lib" / f"python{py_mm}" / "site-packages"
            if src_site.is_dir():
                for item in src_site.iterdir():
                    _copy_tree_entry(item, target_site / item.name)
                installed.append(f"{pkg_name}-{entry['version']}")
    return installed, missing_req


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast verified FreeBSD binary package extractor for DieEngs")
    parser.add_argument("--abi", required=True, help="FreeBSD ABI (e.g. FreeBSD:15:amd64)")
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--branch", default="quarterly", choices=("quarterly", "latest"))
    parser.add_argument("--detect-flavors", action="store_true", help="Print available py3XX flavors for pydantic-core")
    parser.add_argument("--install-runtime", default="", help="Extract a private python3XX runtime package")
    parser.add_argument("--runtime-dir", type=Path, default=None, help="Destination dir for --install-runtime")
    parser.add_argument("--py-mm", default="", help="Python major.minor (e.g. 3.12)")
    parser.add_argument("--target-site", type=Path, default=None)
    parser.add_argument("--require", action="append", default=[], help="Required pkg name or alt1|alt2")
    parser.add_argument("--optional", action="append", default=[], help="Optional pkg name or alt1|alt2")
    parser.add_argument("--trusted-fingerprint", action="append", default=[], help="Additional trusted SHA-256 repo key fingerprint")
    args = parser.parse_args(argv)

    branches = (args.branch, "latest" if args.branch == "quarterly" else "quarterly")
    extra_fps = {fp.strip().lower() for fp in args.trusted_fingerprint if fp.strip()}

    if args.detect_flavors:
        for br in branches:
            try:
                yaml_path = ensure_verified_catalog(args.abi, br, args.cache_dir, extra_fps=extra_fps)
                flavors = detect_available_flavors(yaml_path)
                if flavors:
                    print(" ".join(flavors))
                    return 0
            except Exception as exc:
                print(f"[fetch-freebsd-deps] {br} probe note: {exc}", file=sys.stderr)
        return 1

    if args.install_runtime:
        if args.runtime_dir is None:
            parser.error("--runtime-dir is required with --install-runtime.")
        last_err: Exception | None = None
        for br in branches:
            try:
                ver = install_private_runtime(
                    abi=args.abi,
                    branch=br,
                    cache_dir=args.cache_dir,
                    pkg_name=args.install_runtime,
                    runtime_dir=args.runtime_dir,
                    extra_fps=extra_fps,
                )
                print(f"Installed private runtime ({br}): {ver}")
                return 0
            except Exception as exc:
                last_err = exc
                print(f"[fetch-freebsd-deps] {br} runtime fetch failed: {exc}", file=sys.stderr)
        print(f"[fetch-freebsd-deps] ERROR: {last_err}", file=sys.stderr)
        return 1

    if not args.py_mm or args.target_site is None:
        parser.error("--py-mm and --target-site are required when fetching packages.")

    req_groups = [[x.strip() for x in item.split("|") if x.strip()] for item in args.require]
    opt_groups = [[x.strip() for x in item.split("|") if x.strip()] for item in args.optional]

    last_err = None
    for br in branches:
        try:
            installed, _ = fetch_and_extract_packages(
                abi=args.abi,
                branch=br,
                cache_dir=args.cache_dir,
                py_mm=args.py_mm,
                target_site=args.target_site,
                required_groups=req_groups,
                optional_groups=opt_groups,
                extra_fps=extra_fps,
            )
            print(f"Extracted ({br}): {', '.join(installed)}")
            return 0
        except Exception as exc:
            last_err = exc
            print(f"[fetch-freebsd-deps] {br} failed: {exc}", file=sys.stderr)

    print(f"[fetch-freebsd-deps] ERROR: {last_err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
