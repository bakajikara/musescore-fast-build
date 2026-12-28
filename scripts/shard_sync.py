#!/usr/bin/env python3
"""Transfer sharded .lib/.a outputs and cache deltas between FASTBuild coordinators over TCP 31265."""

from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from typing import Any


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def server_bind(self) -> None:
        # Skip HTTPServer's socket.getfqdn() reverse-DNS lookup, which can stall 15-30s on macOS.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class LimitedReader:
    """Wrap a binary stream so reads stop cleanly at Content-Length bytes."""

    def __init__(self, stream: Any, remaining: int) -> None:
        self._stream = stream
        self._remaining = max(0, int(remaining))

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0 or size > self._remaining:
            to_read = self._remaining
        else:
            to_read = size
        chunk = self._stream.read(to_read)
        self._remaining -= len(chunk)
        return chunk


def normalize_rel_path(path: str, base_dir: str) -> str:
    """Resolve path relative to base_dir using POSIX separators and reject escapes."""
    cleaned = path.replace("\\", os.sep)
    base_abs = os.path.abspath(base_dir)
    if os.path.isabs(cleaned):
        rel = os.path.relpath(os.path.abspath(cleaned), base_abs)
    else:
        rel = os.path.normpath(cleaned)

    rel_posix = rel.replace("\\", "/")
    if rel_posix in ("", ".") or rel_posix.startswith("../") or rel_posix == ".." or os.path.isabs(rel):
        raise ValueError(f"path escapes base directory: {path}")
    return rel_posix


def safe_target_path(dest_dir: str, rel_posix: str) -> str:
    """Join a tar member relative path onto dest_dir and ensure no path traversal."""
    dest_abs = os.path.abspath(dest_dir)
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"unsafe relative tar path: {rel_posix}")
    target = os.path.abspath(os.path.join(dest_abs, *parts))
    if os.path.commonpath([dest_abs, target]) != dest_abs:
        raise ValueError(f"tar path escapes destination: {rel_posix}")
    return target


def extract_tar_stream(
    stream: Any,
    content_length: int,
    dest_map: dict[str, str],
    default_dest: str | None = None,
    skip_existing: bool = False,
    encoding: str = "",
) -> tuple[int, int]:
    """Stream-extract regular files from a raw, gzip, or zstd-compressed tar payload."""
    if content_length <= 0:
        return 0, 0

    limited = LimitedReader(stream, content_length)
    files_extracted = 0
    bytes_extracted = 0

    enc = (encoding or "").strip().lower()
    zstd_proc: subprocess.Popen[bytes] | None = None
    feeder_thread: threading.Thread | None = None
    feeder_err: list[BaseException] = []

    if enc == "zstd":
        zstd_exe = shutil.which("zstd")
        if not zstd_exe:
            raise RuntimeError("received zstd-encoded archive but zstd binary is not installed")
        zstd_proc = subprocess.Popen(
            [zstd_exe, "-d", "-T0", "-q", "-c"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert zstd_proc.stdin is not None and zstd_proc.stdout is not None

        def _feed_zstd() -> None:
            try:
                assert zstd_proc is not None and zstd_proc.stdin is not None
                while True:
                    chunk = limited.read(1024 * 1024)
                    if not chunk:
                        break
                    zstd_proc.stdin.write(chunk)
            except BaseException as exc:  # noqa: BLE001
                feeder_err.append(exc)
            finally:
                try:
                    if zstd_proc is not None and zstd_proc.stdin is not None:
                        zstd_proc.stdin.close()
                except OSError:
                    pass

        feeder_thread = threading.Thread(target=_feed_zstd, daemon=True)
        feeder_thread.start()
        tar_stream: Any = zstd_proc.stdout
        tar_mode = "r|"
    else:
        tar_stream = limited
        tar_mode = "r|*"

    try:
        with tarfile.open(fileobj=tar_stream, mode=tar_mode) as tf:
            for member in tf:
                if not member.isfile():
                    continue
                raw_name = member.name.lstrip("./")
                target_dir = default_dest
                rel_name = raw_name

                if dest_map:
                    matched = False
                    for prefix, mapped_dir in dest_map.items():
                        pref_slash = prefix.rstrip("/") + "/"
                        if raw_name.startswith(pref_slash):
                            target_dir = mapped_dir
                            rel_name = raw_name[len(pref_slash) :]
                            matched = True
                            break
                    if not matched and target_dir is None:
                        continue

                if target_dir is None:
                    continue

                dest_path = safe_target_path(target_dir, rel_name)
                src_fh = tf.extractfile(member)
                if src_fh is None:
                    continue

                if skip_existing and os.path.exists(dest_path):
                    # Drain stream bytes for this member before advancing to the next header.
                    while src_fh.read(1024 * 1024):
                        pass
                    continue

                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                tmp_path = f"{dest_path}.part.{threading.get_ident()}"
                written = 0
                try:
                    with open(tmp_path, "wb") as out_fh:
                        while True:
                            buf = src_fh.read(1024 * 1024)
                            if not buf:
                                break
                            out_fh.write(buf)
                            written += len(buf)
                    os.replace(tmp_path, dest_path)
                    if os.name != "nt" and (member.mode & 0o111):
                        try:
                            os.chmod(dest_path, member.mode & 0o777)
                        except OSError:
                            pass
                except BaseException:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    raise

                files_extracted += 1
                bytes_extracted += written
    finally:
        if zstd_proc is not None:
            if zstd_proc.stdout is not None:
                try:
                    while zstd_proc.stdout.read(65536):
                        pass
                    zstd_proc.stdout.close()
                except OSError:
                    pass
            if feeder_thread is not None:
                feeder_thread.join(timeout=30.0)
            rc = zstd_proc.wait()
            if feeder_err:
                raise feeder_err[0]
            if rc != 0:
                raise RuntimeError(f"zstd decompression failed with exit code {rc}")

    # Drain any remaining padding bytes from the HTTP request body.
    while limited.read(65536):
        pass

    return files_extracted, bytes_extracted


def write_marker(path: str, payload: dict[str, Any]) -> None:
    """Atomically write a JSON completion marker file."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    os.replace(tmp_path, path)


def _validate_target_name(target: str) -> str:
    """Validate and normalize a target identifier used in staging paths and query params."""
    clean = (target or "").strip()
    if not clean:
        return ""
    if "/" in clean or "\\" in clean or ".." in clean or clean in (".", ".."):
        raise ValueError(f"invalid target name: {target}")
    return clean


def parse_target_cache_specs(specs: list[str]) -> dict[str, str]:
    """Parse repeatable 'target=path' CLI mappings for per-target FASTBuild cache dirs."""
    mapping: dict[str, str] = {}
    for raw in specs:
        if "=" not in raw:
            raise ValueError(f"invalid --target-fbuild-cache spec (expected target=path): {raw}")
        target, path = raw.split("=", 1)
        clean_target = _validate_target_name(target)
        clean_path = path.strip()
        if not clean_target or not clean_path:
            raise ValueError(f"invalid --target-fbuild-cache spec: {raw}")
        mapping[clean_target] = clean_path
    return mapping


def apply_staged_libs(stage_dir: str, target: str, build_dir: str) -> int:
    """Move all staged Secondary libraries for target into build_dir using atomic rename where possible."""
    clean_target = _validate_target_name(target)
    if not clean_target:
        raise ValueError("target is required for apply_staged_libs")
    libs_root = os.path.join(stage_dir, clean_target, "libs")
    if not os.path.isdir(libs_root):
        return 0

    moved = 0
    base_abs = os.path.abspath(libs_root)
    for cur, _, filenames in os.walk(base_abs):
        for fname in filenames:
            src_path = os.path.join(cur, fname)
            rel_posix = os.path.relpath(src_path, base_abs).replace("\\", "/")
            dst_path = safe_target_path(build_dir, rel_posix)
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            try:
                os.replace(src_path, dst_path)
            except OSError:
                shutil.move(src_path, dst_path)
            moved += 1

    shutil.rmtree(libs_root, ignore_errors=True)
    return moved


class SyncState:
    """Thread-safe tracker for expected Secondary library and cache uploads."""

    def __init__(
        self,
        expected_shards: int,
        libs_done_file: str = "",
        cache_done_file: str = "",
        stage_dir: str = "",
        targets: list[str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.expected_shards = max(0, int(expected_shards))
        self.libs_done_file = libs_done_file
        self.cache_done_file = cache_done_file
        self.stage_dir = stage_dir
        self.libs_received: dict[str, dict[int, dict[str, int]]] = {}
        self.cache_received: dict[str, dict[int, dict[str, int]]] = {}

        if self.expected_shards == 0:
            if self.stage_dir and targets:
                for raw_target in targets:
                    clean_target = _validate_target_name(raw_target)
                    if not clean_target:
                        continue
                    write_marker(self._marker_path(clean_target, "libs.done"), {"shards": {}})
                    write_marker(self._marker_path(clean_target, "cache.done"), {"shards": {}})
            else:
                if self.libs_done_file:
                    write_marker(self.libs_done_file, {"shards": {}})
                if self.cache_done_file:
                    write_marker(self.cache_done_file, {"shards": {}})
        self.done = False

    def _marker_path(self, target: str, filename: str) -> str:
        if self.stage_dir and target:
            return os.path.join(self.stage_dir, target, filename)
        if filename == "libs.done":
            return self.libs_done_file
        return self.cache_done_file

    def mark_done(self) -> None:
        with self._lock:
            self.done = True

    def is_done(self) -> bool:
        with self._lock:
            return self.done

    def record_libs(self, shard: int, files: int, total_bytes: int, target: str = "") -> tuple[int, bool]:
        key = _validate_target_name(target)
        with self._lock:
            bucket = self.libs_received.setdefault(key, {})
            bucket[shard] = {"files": files, "bytes": total_bytes}
            count = len(bucket)
            complete = count >= self.expected_shards
            marker = self._marker_path(key, "libs.done")
            if complete and marker:
                write_marker(marker, {"target": key, "shards": bucket})
            return count, complete

    def record_cache(self, shard: int, files: int, total_bytes: int, target: str = "") -> tuple[int, bool]:
        key = _validate_target_name(target)
        with self._lock:
            bucket = self.cache_received.setdefault(key, {})
            bucket[shard] = {"files": files, "bytes": total_bytes}
            count = len(bucket)
            complete = count >= self.expected_shards
            marker = self._marker_path(key, "cache.done")
            if complete and marker:
                write_marker(marker, {"target": key, "shards": bucket})
            return count, complete


def start_sync_server(
    port: int,
    build_dir: str,
    fbuild_cache_dir: str,
    qmlcache_dir: str,
    state: SyncState,
    autogen_cache_dir: str = "",
    stage_dir: str = "",
    target_fbuild_caches: dict[str, str] | None = None,
    primary_job_name: str = "",
) -> ReusableThreadingHTTPServer:
    """Start the Primary HTTP receiver listening on TCP port."""
    shutdown_flag = threading.Event()
    cache_map = dict(target_fbuild_caches or {})

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/status":
                payload: dict[str, Any] = {"ok": True, "done": state.is_done()}
                if primary_job_name:
                    payload["primary_job_name"] = primary_job_name
                self._send_json(200, payload)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            content_length = int(self.headers.get("Content-Length") or "0")

            if parsed.path == "/mark-done":
                state.mark_done()
                self._send_json(200, {"ok": True, "done": True})
                return

            if parsed.path == "/shutdown":
                state.mark_done()
                self._send_json(200, {"ok": True})
                shutdown_flag.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            shard_vals = params.get("shard") or []
            if not shard_vals or not shard_vals[0].isdigit():
                self._send_json(400, {"error": "missing numeric shard query parameter"})
                return
            shard_idx = int(shard_vals[0])

            raw_target = (params.get("target") or [""])[0]
            try:
                target_name = _validate_target_name(raw_target)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            target_label = f" [{target_name}]" if target_name else ""

            archive_encoding = (self.headers.get("X-Archive-Encoding") or "").strip().lower()
            t0 = time.monotonic()
            try:
                if parsed.path == "/upload-libs":
                    if stage_dir and target_name:
                        libs_dest = os.path.join(stage_dir, target_name, "libs")
                    else:
                        libs_dest = build_dir
                    if not libs_dest:
                        self._send_json(400, {"error": "no destination configured for libs upload"})
                        return
                    files, total_bytes = extract_tar_stream(
                        stream=self.rfile,
                        content_length=content_length,
                        dest_map={},
                        default_dest=libs_dest,
                        skip_existing=False,
                        encoding=archive_encoding,
                    )
                    count, complete = state.record_libs(shard_idx, files, total_bytes, target=target_name)
                    elapsed = time.monotonic() - t0
                    print(
                        f"Received libs{target_label} from shard {shard_idx} ({count}/{state.expected_shards}): "
                        f"{files} files, {total_bytes / (1024 * 1024):.1f} MiB in {elapsed:.2f}s",
                        flush=True,
                    )
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "target": target_name,
                            "shard": shard_idx,
                            "files": files,
                            "bytes": total_bytes,
                            "complete": complete,
                        },
                    )
                    return

                if parsed.path == "/upload-cache":
                    dest_map: dict[str, str] = {}
                    resolved_fbuild = cache_map.get(target_name, fbuild_cache_dir)
                    if resolved_fbuild:
                        dest_map["fbuild"] = resolved_fbuild
                    if qmlcache_dir:
                        dest_map["qmlcache"] = qmlcache_dir
                    if autogen_cache_dir:
                        dest_map["autogen"] = autogen_cache_dir
                    files, total_bytes = extract_tar_stream(
                        stream=self.rfile,
                        content_length=content_length,
                        dest_map=dest_map,
                        default_dest=None,
                        skip_existing=True,
                        encoding=archive_encoding,
                    )
                    count, complete = state.record_cache(shard_idx, files, total_bytes, target=target_name)
                    elapsed = time.monotonic() - t0
                    print(
                        f"Received cache delta{target_label} from shard {shard_idx} ({count}/{state.expected_shards}): "
                        f"{files} files, {total_bytes / (1024 * 1024):.1f} MiB in {elapsed:.2f}s",
                        flush=True,
                    )
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "target": target_name,
                            "shard": shard_idx,
                            "files": files,
                            "bytes": total_bytes,
                            "complete": complete,
                        },
                    )
                    return

                self._send_json(404, {"error": "unknown endpoint"})
            except Exception as exc:  # noqa: BLE001
                print(
                    f"Error handling {parsed.path}{target_label} from shard {shard_idx}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                self._send_json(500, {"error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ReusableThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def post_tar_file(
    primary_ip: str,
    port: int,
    endpoint: str,
    tar_path: str,
    retry_sec: float = 180.0,
    archive_encoding: str = "",
) -> dict[str, Any]:
    """Stream a tar file from disk to Primary via HTTP POST with connection retries."""
    file_size = os.path.getsize(tar_path)
    deadline = time.monotonic() + retry_sec
    last_err: Exception | None = None

    while time.monotonic() < deadline:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(primary_ip, port, timeout=120.0)
            conn.putrequest("POST", endpoint)
            conn.putheader("Content-Type", "application/x-tar")
            if archive_encoding:
                conn.putheader("X-Archive-Encoding", archive_encoding)
            conn.putheader("Content-Length", str(file_size))
            conn.putheader("Connection", "close")
            conn.endheaders()

            with open(tar_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)

            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return json.loads(raw)
            raise RuntimeError(f"HTTP {resp.status}: {raw}")
        except (OSError, http.client.HTTPException, ValueError, RuntimeError) as exc:
            last_err = exc
            time.sleep(1.5)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    raise RuntimeError(f"Failed to POST {endpoint} to {primary_ip}:{port} within {retry_sec:.0f}s: {last_err}")


def send_libs(
    primary_ip: str,
    port: int,
    shard_idx: int,
    manifest_path: str,
    build_dir: str,
    retry_sec: float = 120.0,
    build_job_name: str = "",
    target: str = "",
) -> dict[str, Any]:
    """Archive this shard's .lib/.a outputs (preferring multi-threaded zstd) and upload to Primary."""
    clean_target = _validate_target_name(target)
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    libraries = manifest.get("libraries") or []

    t0 = time.monotonic()
    zstd_exe = shutil.which("zstd")
    use_zstd = bool(zstd_exe)
    suffix = ".tar.zst" if use_zstd else ".tar.gz"
    with tempfile.NamedTemporaryFile(prefix=f"shard{shard_idx}-libs-", suffix=suffix, delete=False) as tmp:
        tar_path = tmp.name

    try:
        added = 0
        raw_bytes = 0
        resolved: list[tuple[str, str]] = []
        for lib_path in libraries:
            rel_posix = normalize_rel_path(str(lib_path), build_dir)
            full_path = os.path.join(build_dir, *rel_posix.split("/"))
            if not os.path.isfile(full_path):
                raise FileNotFoundError(f"expected shard {shard_idx} library missing: {full_path}")
            raw_bytes += os.path.getsize(full_path)
            resolved.append((full_path, rel_posix))

        if use_zstd and zstd_exe:
            proc = subprocess.Popen(
                [zstd_exe, "-1", "-T0", "-f", "-q", "-o", tar_path],
                stdin=subprocess.PIPE,
            )
            assert proc.stdin is not None
            try:
                with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
                    for full_path, rel_posix in resolved:
                        tf.add(full_path, arcname=rel_posix, recursive=False)
                        added += 1
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"zstd compression failed with exit code {rc}")
            enc_label = "zst"
            archive_encoding = "zstd"
        else:
            with tarfile.open(tar_path, mode="w:gz", compresslevel=1) as tf:
                for full_path, rel_posix in resolved:
                    tf.add(full_path, arcname=rel_posix, recursive=False)
                    added += 1
            enc_label = "gz"
            archive_encoding = ""

        tar_mb = os.path.getsize(tar_path) / (1024 * 1024)
        raw_mb = raw_bytes / (1024 * 1024)
        t_pack = time.monotonic() - t0
        endpoint = f"/upload-libs?shard={shard_idx}"
        if clean_target:
            endpoint += f"&target={urllib.parse.quote(clean_target, safe='')}"
        resp = post_tar_file(
            primary_ip=primary_ip,
            port=port,
            endpoint=endpoint,
            tar_path=tar_path,
            retry_sec=retry_sec,
            archive_encoding=archive_encoding,
        )
        t_total = time.monotonic() - t0
        job_label = f" (job '{build_job_name}')" if build_job_name else ""
        target_label = f" [{clean_target}]" if clean_target else ""
        print(
            f"Uploaded shard {shard_idx} libs{target_label} to {primary_ip}:{port}{job_label}: "
            f"{added} files ({raw_mb:.1f} MiB -> {tar_mb:.1f} MiB {enc_label}, pack {t_pack:.2f}s, total {t_total:.2f}s)",
            flush=True,
        )
        return resp
    finally:
        if os.path.exists(tar_path):
            try:
                os.remove(tar_path)
            except OSError:
                pass


def list_relative_files(root_dir: str) -> set[str]:
    """Return all relative file paths under root_dir using POSIX separators."""
    result: set[str] = set()
    if not root_dir or not os.path.isdir(root_dir):
        return result
    base = os.path.abspath(root_dir)
    for cur, _, filenames in os.walk(base):
        for fname in filenames:
            full = os.path.join(cur, fname)
            rel = os.path.relpath(full, base).replace("\\", "/")
            result.add(rel)
    return result


def snapshot_cache(
    fbuild_cache_dir: str,
    qmlcache_dir: str,
    out_path: str,
    autogen_cache_dir: str = "",
) -> None:
    """Save the set of existing cache files prior to running FBuild."""
    payload = {
        "fbuild": sorted(list_relative_files(fbuild_cache_dir)),
        "qmlcache": sorted(list_relative_files(qmlcache_dir)),
        "autogen": sorted(list_relative_files(autogen_cache_dir)),
    }
    write_marker(out_path, payload)


def send_cache_delta(
    primary_ip: str,
    port: int,
    shard_idx: int,
    snapshot_path: str,
    fbuild_cache_dir: str,
    qmlcache_dir: str,
    retry_sec: float = 60.0,
    autogen_cache_dir: str = "",
    build_job_name: str = "",
    target: str = "",
) -> dict[str, Any]:
    """Upload only newly created FASTBuild, qmlcachegen, and autogen cache files to Primary."""
    clean_target = _validate_target_name(target)
    before_fbuild: set[str] = set()
    before_qml: set[str] = set()
    before_autogen: set[str] = set()
    if snapshot_path and os.path.isfile(snapshot_path):
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snap = json.load(fh)
        before_fbuild = set(snap.get("fbuild") or [])
        before_qml = set(snap.get("qmlcache") or [])
        before_autogen = set(snap.get("autogen") or [])

    new_fbuild = sorted(list_relative_files(fbuild_cache_dir) - before_fbuild)
    new_qml = sorted(list_relative_files(qmlcache_dir) - before_qml)
    new_autogen = sorted(list_relative_files(autogen_cache_dir) - before_autogen)

    t0 = time.monotonic()
    with tempfile.NamedTemporaryFile(prefix=f"shard{shard_idx}-cache-", suffix=".tar", delete=False) as tmp:
        tar_path = tmp.name

    try:
        added = 0
        with tarfile.open(tar_path, mode="w") as tf:
            for rel in new_fbuild:
                full = os.path.join(fbuild_cache_dir, *rel.split("/"))
                if os.path.isfile(full):
                    tf.add(full, arcname=f"fbuild/{rel}", recursive=False)
                    added += 1
            for rel in new_qml:
                full = os.path.join(qmlcache_dir, *rel.split("/"))
                if os.path.isfile(full):
                    tf.add(full, arcname=f"qmlcache/{rel}", recursive=False)
                    added += 1
            for rel in new_autogen:
                full = os.path.join(autogen_cache_dir, *rel.split("/"))
                if os.path.isfile(full):
                    tf.add(full, arcname=f"autogen/{rel}", recursive=False)
                    added += 1

        tar_mb = os.path.getsize(tar_path) / (1024 * 1024)
        endpoint = f"/upload-cache?shard={shard_idx}"
        if clean_target:
            endpoint += f"&target={urllib.parse.quote(clean_target, safe='')}"
        resp = post_tar_file(
            primary_ip=primary_ip,
            port=port,
            endpoint=endpoint,
            tar_path=tar_path,
            retry_sec=retry_sec,
        )
        elapsed = time.monotonic() - t0
        job_label = f" (job '{build_job_name}')" if build_job_name else ""
        target_label = f" [{clean_target}]" if clean_target else ""
        print(
            f"Uploaded shard {shard_idx} cache delta{target_label} to {primary_ip}:{port}{job_label}: "
            f"{added} new files ({tar_mb:.1f} MiB in {elapsed:.2f}s)",
            flush=True,
        )
        return resp
    finally:
        if os.path.exists(tar_path):
            try:
                os.remove(tar_path)
            except OSError:
                pass


def _job_caller_prefix(job_name: str) -> str:
    """Return the reusable-workflow caller prefix before ' / ', or empty string."""
    if " / " in job_name:
        return job_name.rsplit(" / ", 1)[0]
    return ""


def _scope_jobs_to_current_caller(
    jobs: list[dict[str, Any]],
    runner_name: str = "",
) -> list[dict[str, Any]]:
    """Restrict run jobs to the caller workflow matching this runner."""
    if not jobs:
        return []

    target_runner = (runner_name or os.environ.get("RUNNER_NAME", "")).strip()
    caller_prefix: str | None = None

    if target_runner:
        runner_jobs = [j for j in jobs if str(j.get("runner_name") or "") == target_runner]
        active_runner_jobs = [j for j in runner_jobs if j.get("status") == "in_progress"]
        candidates = active_runner_jobs if active_runner_jobs else runner_jobs
        if candidates:
            self_job = max(candidates, key=lambda j: int(j.get("id") or 0))
            caller_prefix = _job_caller_prefix(str(self_job.get("name") or ""))

    if caller_prefix is None:
        active_jobs = [j for j in jobs if j.get("status") == "in_progress"]
        pool = active_jobs if active_jobs else jobs
        newest_job = max(pool, key=lambda j: int(j.get("id") or 0))
        caller_prefix = _job_caller_prefix(str(newest_job.get("name") or ""))

    return [j for j in jobs if _job_caller_prefix(str(j.get("name") or "")) == caller_prefix]


def _fetch_scoped_run_jobs() -> list[dict[str, Any]] | None:
    """Fetch all paginated jobs for this attempt scoped to the current caller workflow."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
    if not repo or not run_id or not attempt or not shutil.which("gh"):
        return None
    try:
        out = subprocess.check_output(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        raw = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    all_jobs: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for page in raw:
            if isinstance(page, dict):
                all_jobs.extend(page.get("jobs") or [])
    elif isinstance(raw, dict):
        all_jobs.extend(raw.get("jobs") or [])

    return _scope_jobs_to_current_caller(all_jobs)


def check_failed_secondary_jobs(secondary_job_names: list[str]) -> str | None:
    """Return an error description if any Secondary coordinator GitHub Actions job failed."""
    if not secondary_job_names:
        return None
    jobs = _fetch_scoped_run_jobs()
    if jobs is None:
        return None

    wanted = set(secondary_job_names)
    for job in jobs:
        name = str(job.get("name") or "")
        base_name = name.rsplit(" / ", 1)[-1]
        if name not in wanted and base_name not in wanted:
            continue
        if job.get("status") == "completed" and job.get("conclusion") != "success":
            return f"Secondary coordinator job '{name}' ended with conclusion={job.get('conclusion')}"
    return None


def wait_for_marker(
    done_file: str,
    timeout_sec: float,
    secondary_jobs_csv: str = "",
) -> bool:
    """Wait until done_file exists, aborting early if a Secondary job fails."""
    secondary_jobs = [s.strip() for s in secondary_jobs_csv.split(",") if s.strip()]
    start = time.monotonic()
    deadline = start + timeout_sec
    last_api_check = 0.0

    while time.monotonic() < deadline:
        if os.path.isfile(done_file):
            elapsed = time.monotonic() - start
            print(f"Marker ready ({done_file}) after {elapsed:.2f}s", flush=True)
            return True

        now = time.monotonic()
        if secondary_jobs and (now - last_api_check) >= 15.0:
            last_api_check = now
            failure = check_failed_secondary_jobs(secondary_jobs)
            if failure:
                raise RuntimeError(failure)

        time.sleep(0.25)

    return False


def wait_for_server_ready(port: int, timeout_sec: float = 15.0) -> bool:
    """Poll local TCP port until the sync receiver responds to /health."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            if resp.status == 200:
                print(f"Primary shard sync receiver ready on TCP {port}", flush=True)
                return True
        except (OSError, http.client.HTTPException):
            time.sleep(0.25)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    return False


def send_mark_done(port: int) -> None:
    """Notify the local Primary control server that compilation is complete."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("POST", "/mark-done", body=b"", headers={"Content-Length": "0"})
        conn.getresponse().read()
    except OSError:
        pass
    finally:
        conn.close()


def send_shutdown(port: int) -> None:
    """Ask the local Primary sync receiver to shut down cleanly."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("POST", "/shutdown", body=b"", headers={"Content-Length": "0"})
        conn.getresponse().read()
    except OSError:
        pass
    finally:
        conn.close()


def query_primary_status(primary_ip: str, port: int, timeout_sec: float = 1.5) -> dict[str, Any] | None:
    """Query GET /status on Primary's control port; return None when unreachable."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(primary_ip, port, timeout=timeout_sec)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status == 200:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    return None


def check_github_build_done(job_name: str, step_name: str) -> str:
    """Fallback GitHub API check when Primary's control port has not been seen yet."""
    jobs = _fetch_scoped_run_jobs()
    if jobs is None:
        return "api_error"

    if job_name == "__ALL_COORDINATORS__":
        nodes = [j for j in jobs if str(j.get("name") or "").rsplit(" / ", 1)[-1].startswith("node (")]
        for j in nodes:
            for s in j.get("steps") or []:
                if s.get("name") in (
                    "Generate PortableApps launcher",
                    "Package AppImage",
                    "Run distributed tests",
                    "Prepare caches and write summary",
                ):
                    if s.get("status") in ("in_progress", "completed") and s.get("conclusion") != "skipped":
                        return "done:primary_post"
        coords = []
        for j in nodes:
            steps = j.get("steps") or []
            is_coord = any(
                s.get("name") in ("Restore Qt cache", "Prepare workspace and tools", step_name)
                and s.get("conclusion") != "skipped"
                and s.get("status") in ("in_progress", "completed")
                for s in steps
            )
            if is_coord:
                coords.append(j)
        if coords:
            active = [
                j
                for j in coords
                if j.get("status") != "completed"
                and not any(s.get("name") == step_name and s.get("status") == "completed" for s in (j.get("steps") or []))
            ]
            if not active:
                return "done:all_coords"
        return "running"

    matched = None
    for j in sorted(jobs, key=lambda item: int(item.get("id") or 0), reverse=True):
        name = str(j.get("name") or "")
        base_name = name.rsplit(" / ", 1)[-1]
        if name == job_name or base_name == job_name:
            matched = j
            break
    if matched is None:
        return "pending"
    if matched.get("status") == "completed":
        return f"done:job:{matched.get('conclusion') or 'unknown'}"
    for s in matched.get("steps") or []:
        if s.get("name") == step_name and s.get("status") == "completed":
            return "done:step"
    return "running"


def wait_for_primary_done(
    primary_ip: str,
    port: int,
    build_job_name: str = "",
    build_step_name: str = "Configure and build with FASTBuild",
    poll_sec: float = 1.0,
    api_poll_sec: float = 10.0,
    timeout_sec: float = 3600.0,
) -> str:
    """Wait until Primary signals build completion on control port, falling back to GitHub API."""
    start = time.monotonic()
    deadline = start + timeout_sec
    seen_server = False
    consecutive_misses = 0
    last_api_check = start

    while time.monotonic() < deadline:
        if primary_ip:
            status = query_primary_status(primary_ip, port)
            if status is not None:
                consecutive_misses = 0
                if not seen_server:
                    seen_server = True
                    job_label = f", job '{build_job_name}'" if build_job_name else ""
                    print(f"Connected to Primary control server at {primary_ip}:{port}{job_label}", flush=True)
                if status.get("done"):
                    return "done:control_done"
            elif seen_server:
                consecutive_misses += 1
                if consecutive_misses >= 5:
                    return "done:control_closed"

        now = time.monotonic()
        if not seen_server and build_job_name and (now - last_api_check) >= api_poll_sec:
            last_api_check = now
            state = check_github_build_done(build_job_name, build_step_name)
            if state.startswith("done:"):
                return state

        time.sleep(poll_sec)

    return "done:timeout"


def main() -> int:
    parser = argparse.ArgumentParser(description="Sharded FASTBuild library and cache sync helper")
    parser.add_argument(
        "--mode",
        required=True,
        choices=[
            "receive",
            "wait-ready",
            "send-libs",
            "apply-libs",
            "snapshot-cache",
            "send-cache",
            "wait",
            "mark-done",
            "wait-done",
            "shutdown",
        ],
    )
    parser.add_argument("--port", type=int, default=31265)
    parser.add_argument("--primary-ip", default="")
    parser.add_argument("--shard", type=int, default=1)
    parser.add_argument("--expected-shards", type=int, default=0)
    parser.add_argument("--build-dir", default="")
    parser.add_argument("--stage-dir", default="")
    parser.add_argument("--target", default="")
    parser.add_argument("--targets", default="")
    parser.add_argument("--target-fbuild-cache", action="append", default=[])
    parser.add_argument("--fbuild-cache-dir", default="")
    parser.add_argument("--qmlcache-dir", default="")
    parser.add_argument("--autogen-cache-dir", default="")
    parser.add_argument("--manifest", default="")
    parser.add_argument("--snapshot", default="")
    parser.add_argument("--libs-done-file", default="")
    parser.add_argument("--cache-done-file", default="")
    parser.add_argument("--done-file", default="")
    parser.add_argument("--secondary-jobs", default="")
    parser.add_argument("--build-job-name", default="")
    parser.add_argument("--build-step-name", default="Configure and build with FASTBuild")
    parser.add_argument("--timeout", type=float, default=900.0)
    args = parser.parse_args()

    if args.mode == "receive":
        targets = [t.strip() for t in args.targets.split(",") if t.strip()]
        target_caches = parse_target_cache_specs(args.target_fbuild_cache)
        state = SyncState(
            expected_shards=args.expected_shards,
            libs_done_file=args.libs_done_file,
            cache_done_file=args.cache_done_file,
            stage_dir=args.stage_dir,
            targets=targets,
        )
        server = start_sync_server(
            port=args.port,
            build_dir=args.build_dir,
            fbuild_cache_dir=args.fbuild_cache_dir,
            qmlcache_dir=args.qmlcache_dir,
            state=state,
            autogen_cache_dir=args.autogen_cache_dir,
            stage_dir=args.stage_dir,
            target_fbuild_caches=target_caches,
            primary_job_name=args.build_job_name,
        )
        targets_label = f", targets={','.join(targets)}" if targets else ""
        print(
            f"Primary shard sync receiver listening on TCP {args.port} "
            f"(expecting {args.expected_shards} secondary shards{targets_label})",
            flush=True,
        )
        try:
            # Block main thread until /shutdown stops serve_forever.
            while True:
                time.sleep(1.0)
                if server._BaseServer__is_shut_down.is_set():  # type: ignore[attr-defined]
                    break
        except KeyboardInterrupt:
            server.shutdown()
        finally:
            server.server_close()
        return 0

    if args.mode == "wait-ready":
        if not wait_for_server_ready(args.port, timeout_sec=args.timeout):
            print(f"::error::Shard sync receiver not ready on TCP {args.port}", file=sys.stderr)
            return 1
        return 0

    if args.mode == "send-libs":
        send_libs(
            primary_ip=args.primary_ip,
            port=args.port,
            shard_idx=args.shard,
            manifest_path=args.manifest,
            build_dir=args.build_dir,
            retry_sec=args.timeout,
            build_job_name=args.build_job_name,
            target=args.target,
        )
        return 0

    if args.mode == "apply-libs":
        moved = apply_staged_libs(
            stage_dir=args.stage_dir,
            target=args.target,
            build_dir=args.build_dir,
        )
        print(f"Applied {moved} staged secondary libs [{args.target}] into {args.build_dir}", flush=True)
        return 0

    if args.mode == "snapshot-cache":
        snapshot_cache(
            fbuild_cache_dir=args.fbuild_cache_dir,
            qmlcache_dir=args.qmlcache_dir,
            out_path=args.snapshot,
            autogen_cache_dir=args.autogen_cache_dir,
        )
        return 0

    if args.mode == "send-cache":
        send_cache_delta(
            primary_ip=args.primary_ip,
            port=args.port,
            shard_idx=args.shard,
            snapshot_path=args.snapshot,
            fbuild_cache_dir=args.fbuild_cache_dir,
            qmlcache_dir=args.qmlcache_dir,
            retry_sec=args.timeout,
            autogen_cache_dir=args.autogen_cache_dir,
            build_job_name=args.build_job_name,
            target=args.target,
        )
        return 0

    if args.mode == "wait":
        ok = wait_for_marker(
            done_file=args.done_file,
            timeout_sec=args.timeout,
            secondary_jobs_csv=args.secondary_jobs,
        )
        if not ok:
            print(f"::error::Timed out after {args.timeout:.0f}s waiting for {args.done_file}", file=sys.stderr)
            return 1
        return 0

    if args.mode == "mark-done":
        send_mark_done(args.port)
        return 0

    if args.mode == "wait-done":
        reason = wait_for_primary_done(
            primary_ip=args.primary_ip,
            port=args.port,
            build_job_name=args.build_job_name,
            build_step_name=args.build_step_name,
            timeout_sec=args.timeout,
        )
        job_label = f" (job '{args.build_job_name}')" if args.build_job_name else ""
        print(f"Primary{job_label} build finished ({reason}); exiting wait-done.", flush=True)
        return 0

    if args.mode == "shutdown":
        send_shutdown(args.port)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
