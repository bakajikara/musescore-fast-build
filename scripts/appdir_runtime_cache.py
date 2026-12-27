#!/usr/bin/env python3
"""Cache the linuxdeploy + Qt runtime layer of a MuseScore Linux AppDir across CI runs."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Any

QML_IMPORT_RE = re.compile(r"^\s*import\s+(Qt[A-Za-z0-9_.]+[^\n\r;]*)")


def _is_elf_file(path: str) -> bool:
    """Return True if path is a regular non-symlink file starting with the ELF magic bytes."""
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def walk_appdir_entries(appdir: str) -> tuple[set[str], set[str]]:
    """Return (file_and_symlink_relpaths, dir_relpaths) under appdir without traversing top-level usr -> . symlink."""
    base = os.path.abspath(appdir)
    entries: set[str] = set()
    dirs: set[str] = set()
    for root, dirnames, filenames in os.walk(base, followlinks=False):
        rel_root = os.path.relpath(root, base)
        if rel_root == ".":
            rel_root = ""
        # Skip the self-referential AppDir/usr -> . symlink so entries are never duplicated.
        kept_dirs: list[str] = []
        for dname in dirnames:
            full_d = os.path.join(root, dname)
            rel_d = f"{rel_root}/{dname}" if rel_root else dname
            if rel_d == "usr" and os.path.islink(full_d):
                continue
            if os.path.islink(full_d):
                entries.add(rel_d)
            else:
                dirs.add(rel_d)
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            rel_f = f"{rel_root}/{fname}" if rel_root else fname
            entries.add(rel_f)

    return entries, dirs


def _readelf_needed(path: str) -> list[str]:
    """Return sorted DT_NEEDED library names for an ELF binary using readelf."""
    readelf_exe = shutil.which("readelf")
    if not readelf_exe:
        return []
    try:
        out = subprocess.check_output(
            [readelf_exe, "-d", path],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    needed: list[str] = []
    for line in out.splitlines():
        if "(NEEDED)" in line and "[" in line and "]" in line:
            start = line.rfind("[") + 1
            end = line.rfind("]")
            if end > start:
                needed.append(line[start:end].strip())
    return sorted(set(needed))


def _scan_qml_imports(repo_dir: str) -> list[str]:
    """Collect sorted unique 'import Qt...' lines across MuseScore QML sources."""
    if not repo_dir or not os.path.isdir(repo_dir):
        return []
    imports: set[str] = set()
    for sub in ("src", "share", os.path.join("muse", "src")):
        scan_root = os.path.join(repo_dir, sub)
        if not os.path.isdir(scan_root):
            continue
        for root, _, filenames in os.walk(scan_root):
            for fname in filenames:
                if not fname.endswith(".qml"):
                    continue
                full = os.path.join(root, fname)
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            m = QML_IMPORT_RE.match(line)
                            if m:
                                imports.add(" ".join(m.group(1).split()))
                except OSError:
                    continue
    return sorted(imports)


def compute_runtime_key(
    appdir: str,
    target: str,
    qt_version: str,
    make_appimage_path: str = "",
    repo_dir: str = "",
    extras: list[str] | None = None,
) -> str:
    """Compute a deterministic 16-hex cache key covering Qt, OS, packaging script, ELF NEEDED deps, and QML imports."""
    h = hashlib.sha256()
    h.update(f"schema=v1\ntarget={target}\nqt={qt_version}\n".encode("utf-8"))
    for extra in sorted(extras or []):
        h.update(f"extra={extra}\n".encode("utf-8"))

    if os.path.isfile("/etc/os-release"):
        try:
            with open("/etc/os-release", "rb") as fh:
                h.update(b"os-release=\n")
                h.update(fh.read())
                h.update(b"\n")
        except OSError:
            pass

    if make_appimage_path and os.path.isfile(make_appimage_path):
        with open(make_appimage_path, "rb") as fh:
            h.update(b"make_appimage=\n")
            h.update(fh.read())
            h.update(b"\n")

    # Hash DT_NEEDED shared libraries of all installed AppDir ELF files (excluding findlib).
    base = os.path.abspath(appdir)
    for sub in ("bin", "lib"):
        sub_dir = os.path.join(base, sub)
        if not os.path.isdir(sub_dir):
            continue
        for fname in sorted(os.listdir(sub_dir)):
            if sub == "bin" and fname == "findlib":
                continue
            full = os.path.join(sub_dir, fname)
            if _is_elf_file(full):
                needed = _readelf_needed(full)
                h.update(f"elf:{sub}/{fname}={','.join(needed)}\n".encode("utf-8"))

    for imp in _scan_qml_imports(repo_dir):
        h.update(f"qml:{imp}\n".encode("utf-8"))

    return h.hexdigest()[:16]


def snapshot_pre(appdir: str, out_path: str) -> int:
    """Record AppDir entries prior to linuxdeploy so save() captures only the runtime delta."""
    entries, _ = walk_appdir_entries(appdir)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump({"files": sorted(entries)}, fh)
    return len(entries)


def _get_rpath(path: str, patchelf_exe: str) -> str:
    try:
        out = subprocess.check_output(
            [patchelf_exe, "--print-rpath", path],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _set_rpath(path: str, rpath: str, patchelf_exe: str) -> None:
    subprocess.run(
        [patchelf_exe, "--set-rpath", rpath, path],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def save_runtime(
    appdir: str,
    pre_snapshot_path: str,
    cache_dir: str,
    key: str,
) -> dict[str, Any]:
    """Archive all files added by linuxdeploy/make_appimage.sh along with removed paths and patched rpaths."""
    t0 = time.monotonic()
    with open(pre_snapshot_path, "r", encoding="utf-8") as fh:
        pre_files = set(json.load(fh).get("files") or [])

    post_files, _ = walk_appdir_entries(appdir)
    added_files = sorted(post_files - pre_files)
    removed_files = sorted(pre_files - post_files)

    base = os.path.abspath(appdir)
    rpaths: dict[str, str] = {}
    patchelf_exe = shutil.which("patchelf")
    if patchelf_exe:
        for rel in sorted(pre_files & post_files):
            if rel == "bin/findlib":
                continue
            full = os.path.join(base, *rel.split("/"))
            if _is_elf_file(full):
                rp = _get_rpath(full, patchelf_exe)
                if rp:
                    rpaths[rel] = rp

    os.makedirs(cache_dir, exist_ok=True)
    zstd_exe = shutil.which("zstd")
    archive_name = "runtime.tar.zst" if zstd_exe else "runtime.tar.gz"
    archive_path = os.path.join(cache_dir, archive_name)
    tmp_archive = f"{archive_path}.tmp.{os.getpid()}"

    try:
        if zstd_exe:
            proc = subprocess.Popen(
                [zstd_exe, "-1", "-T0", "-f", "-q", "-o", tmp_archive],
                stdin=subprocess.PIPE,
            )
            assert proc.stdin is not None
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
                    for rel in added_files:
                        full = os.path.join(base, *rel.split("/"))
                        tf.add(full, arcname=rel, recursive=False)
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"zstd compression failed with exit code {rc}")
        else:
            with tarfile.open(tmp_archive, mode="w:gz", compresslevel=1) as tf:
                for rel in added_files:
                    full = os.path.join(base, *rel.split("/"))
                    tf.add(full, arcname=rel, recursive=False)

        os.replace(tmp_archive, archive_path)
    except BaseException:
        if os.path.exists(tmp_archive):
            try:
                os.remove(tmp_archive)
            except OSError:
                pass
        raise

    # Clean up stale alternate archive extension if switching compression tools.
    other_name = "runtime.tar.gz" if archive_name == "runtime.tar.zst" else "runtime.tar.zst"
    other_path = os.path.join(cache_dir, other_name)
    if os.path.exists(other_path):
        try:
            os.remove(other_path)
        except OSError:
            pass

    meta = {
        "schema": "v1",
        "key": key,
        "archive": archive_name,
        "added_count": len(added_files),
        "removed_files": removed_files,
        "rpaths": rpaths,
    }
    meta_path = os.path.join(cache_dir, "meta.json")
    tmp_meta = f"{meta_path}.tmp.{os.getpid()}"
    with open(tmp_meta, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    os.replace(tmp_meta, meta_path)

    size_mb = os.path.getsize(archive_path) / (1024 * 1024)
    elapsed = time.monotonic() - t0
    print(
        f"Saved AppDir runtime cache ({key}): {len(added_files)} files "
        f"({size_mb:.1f} MiB {archive_name}, {len(removed_files)} removed, {len(rpaths)} rpaths) in {elapsed:.2f}s",
        flush=True,
    )
    return meta


def restore_runtime(appdir: str, cache_dir: str, key: str) -> bool:
    """Overlay cached runtime files onto AppDir, remove unwanted libs, and patch rpaths. Returns True on hit."""
    t0 = time.monotonic()
    meta_path = os.path.join(cache_dir, "meta.json")
    if not os.path.isfile(meta_path):
        print(f"AppDir runtime cache MISS (no metadata, want={key})", flush=True)
        return False

    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        print(f"AppDir runtime cache MISS (invalid metadata, want={key})", flush=True)
        return False

    cached_key = str(meta.get("key") or "")
    archive_name = str(meta.get("archive") or "")
    archive_path = os.path.join(cache_dir, archive_name)
    if cached_key != key or not archive_name or not os.path.isfile(archive_path):
        print(f"AppDir runtime cache MISS (cached={cached_key or 'none'}, want={key})", flush=True)
        return False

    rpaths = meta.get("rpaths") or {}
    patchelf_exe = shutil.which("patchelf")
    if rpaths and not patchelf_exe:
        print("AppDir runtime cache MISS (patchelf not available to apply rpaths)", flush=True)
        return False

    base = os.path.abspath(appdir)

    def _extract_tar(tf: tarfile.TarFile) -> None:
        if sys.version_info >= (3, 12):
            tf.extractall(path=base, filter="fully_trusted")
        else:
            tf.extractall(path=base)

    if archive_name.endswith(".zst"):
        zstd_exe = shutil.which("zstd")
        if not zstd_exe:
            print("AppDir runtime cache MISS (zstd not available to extract archive)", flush=True)
            return False
        zstd_proc = subprocess.Popen(
            [zstd_exe, "-d", "-T0", "-q", "-c", archive_path],
            stdout=subprocess.PIPE,
        )
        assert zstd_proc.stdout is not None
        try:
            with tarfile.open(fileobj=zstd_proc.stdout, mode="r|") as tf:
                _extract_tar(tf)
        finally:
            zstd_proc.stdout.close()
        rc = zstd_proc.wait()
        if rc != 0:
            raise RuntimeError(f"zstd extract failed with exit code {rc}")
    else:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            _extract_tar(tf)

    for rel in meta.get("removed_files") or []:
        target_path = os.path.join(base, *str(rel).split("/"))
        if os.path.lexists(target_path):
            if os.path.isdir(target_path) and not os.path.islink(target_path):
                shutil.rmtree(target_path)
            else:
                os.remove(target_path)

    patched = 0
    if rpaths and patchelf_exe:
        work: list[tuple[str, str]] = []
        for rel, rp in rpaths.items():
            full = os.path.join(base, *str(rel).split("/"))
            if _is_elf_file(full):
                work.append((full, str(rp)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, os.cpu_count() or 4)) as pool:
            futs = [pool.submit(_set_rpath, full, rp, patchelf_exe) for full, rp in work]
            for fut in futs:
                fut.result()
        patched = len(work)

    elapsed = time.monotonic() - t0
    print(
        f"AppDir runtime cache HIT ({key}): restored {meta.get('added_count', 0)} files, "
        f"removed {len(meta.get('removed_files') or [])}, patched {patched} rpaths in {elapsed:.2f}s",
        flush=True,
    )
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage cached Linux AppDir Qt/system runtime layers.")
    parser.add_argument("--mode", required=True, choices=["key", "snapshot-pre", "save", "restore"])
    parser.add_argument("--appdir", required=True)
    parser.add_argument("--target", default="linux_x64")
    parser.add_argument("--qt-version", default="")
    parser.add_argument("--make-appimage", default="")
    parser.add_argument("--repo-dir", default="")
    parser.add_argument("--extra", action="append", default=[])
    parser.add_argument("--out", default="")
    parser.add_argument("--pre-snapshot", default="")
    parser.add_argument("--cache-dir", default="")
    parser.add_argument("--key", default="")
    args = parser.parse_args()

    if args.mode == "key":
        print(
            compute_runtime_key(
                appdir=args.appdir,
                target=args.target,
                qt_version=args.qt_version,
                make_appimage_path=args.make_appimage,
                repo_dir=args.repo_dir,
                extras=args.extra,
            )
        )
        return 0

    if args.mode == "snapshot-pre":
        if not args.out:
            print("--out is required for snapshot-pre", file=sys.stderr)
            return 2
        snapshot_pre(args.appdir, args.out)
        return 0

    if args.mode == "save":
        if not args.pre_snapshot or not args.cache_dir or not args.key:
            print("--pre-snapshot, --cache-dir, and --key are required for save", file=sys.stderr)
            return 2
        save_runtime(args.appdir, args.pre_snapshot, args.cache_dir, args.key)
        return 0

    if args.mode == "restore":
        if not args.cache_dir or not args.key:
            print("--cache-dir and --key are required for restore", file=sys.stderr)
            return 2
        return 0 if restore_runtime(args.appdir, args.cache_dir, args.key) else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
