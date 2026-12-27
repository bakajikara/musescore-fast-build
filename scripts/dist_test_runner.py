#!/usr/bin/env python3
"""Run distributed MuseScore unit tests (utest) and visual tests (vtest) over Tailscale."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import http.server
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from typing import Any


VTEST_SUITES: list[dict[str, Any]] = [
    {
        "name": "pngs",
        "scores_rel": "vtest/scores",
        "dpi": 180,
        "style_rel": "",
        "gp_linked": False,
    },
    {
        "name": "pngs_small",
        "scores_rel": "vtest/scores_small",
        "dpi": 460,
        "style_rel": "vtest/small.mss",
        "gp_linked": False,
    },
    {
        "name": "pngs_gp_small",
        "scores_rel": "vtest/gp_small",
        "dpi": 460,
        "style_rel": "vtest/small.mss",
        "gp_linked": True,
    },
]


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


def _safe_rel_under(path: str, root: str) -> str | None:
    """Return normalized POSIX path relative to root, or None if path is outside root."""
    abs_root = os.path.abspath(root)
    abs_path = os.path.abspath(path)
    try:
        if os.path.commonpath([abs_root, abs_path]) != abs_root:
            return None
    except ValueError:
        return None
    rel = os.path.relpath(abs_path, abs_root).replace("\\", "/")
    if rel in ("", ".") or rel.startswith("../"):
        return None
    return rel


def _safe_join(root: str, rel_posix: str) -> str:
    """Safely join a relative POSIX path onto root, rejecting traversal attempts."""
    abs_root = os.path.abspath(root)
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"unsafe relative path: {rel_posix}")
    target = os.path.abspath(os.path.join(abs_root, *parts))
    if os.path.commonpath([abs_root, target]) != abs_root:
        raise ValueError(f"path escapes root: {rel_posix}")
    return target


def _base_test_env(qt_dir: str = "") -> dict[str, str]:
    """Build environment variables matching upstream MuseScore headless utest/vtest runs."""
    env = os.environ.copy()
    env["ASAN_OPTIONS"] = "detect_leaks=0:new_delete_type_mismatch=0"
    env["GTEST_COLOR"] = "1"
    if qt_dir:
        env["QT_DIR"] = qt_dir
        env["QT_ROOT_DIR"] = qt_dir
        qt_lib = os.path.join(qt_dir, "lib")
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        if os.path.isdir(qt_lib) and qt_lib not in existing_ld.split(":"):
            env["LD_LIBRARY_PATH"] = f"{qt_lib}:{existing_ld}" if existing_ld else qt_lib
    return env


def _probe_gtest_case_count(binary_path: str, env: dict[str, str]) -> int:
    """Return number of GoogleTest cases in binary_path, or 0 if not a GoogleTest binary."""
    if not os.path.isfile(binary_path):
        return 0
    try:
        res = subprocess.run(
            [binary_path, "--gtest_list_tests"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if res.returncode != 0:
        return 0

    count = 0
    for line in res.stdout.splitlines():
        if line.startswith("  ") and line.strip() and not line.strip().startswith("#"):
            count += 1
    return count


def discover_utest_tasks(
    build_dir: str,
    test_regex: str = "",
    max_gtest_shards: int = 8,
    qt_dir: str = "",
) -> list[dict[str, Any]]:
    """Discover CTest unit tests and shard large GoogleTest binaries for parallel execution."""
    abs_build = os.path.abspath(build_dir)
    cmd = ["ctest", "--show-only=json-v1"]
    if test_regex:
        cmd.extend(["-R", test_regex])

    res = subprocess.run(cmd, cwd=abs_build, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ctest discovery failed (code {res.returncode}): {res.stderr.strip()}")

    data = json.loads(res.stdout)
    tests = data.get("tests") or []
    env = _base_test_env(qt_dir)
    env["QT_QPA_PLATFORM"] = "minimal:enable_fonts"

    raw_tasks: list[dict[str, Any]] = []
    for entry in tests:
        name = str(entry.get("name") or "")
        command = [str(c) for c in (entry.get("command") or [])]
        if not name or not command:
            continue

        work_dir = abs_build
        for prop in entry.get("properties") or []:
            if prop.get("name") == "WORKING_DIRECTORY" and prop.get("value"):
                work_dir = str(prop["value"])
                break

        binary_abs = command[0]
        binary_rel = _safe_rel_under(binary_abs, abs_build) or ""
        work_rel = _safe_rel_under(work_dir, abs_build) or "."
        case_count = _probe_gtest_case_count(binary_abs, env)

        if max_gtest_shards > 1 and case_count >= 24:
            shards = min(max_gtest_shards, max(2, (case_count + 15) // 16))
            for shard_idx in range(shards):
                raw_tasks.append(
                    {
                        "name": f"{name} [shard {shard_idx + 1}/{shards}]",
                        "base_name": name,
                        "command": command,
                        "binary_rel": binary_rel,
                        "work_rel": work_rel,
                        "gtest_shard_index": shard_idx,
                        "gtest_total_shards": shards,
                        "weight": max(1, case_count // shards),
                    }
                )
        else:
            raw_tasks.append(
                {
                    "name": name,
                    "base_name": name,
                    "command": command,
                    "binary_rel": binary_rel,
                    "work_rel": work_rel,
                    "gtest_shard_index": -1,
                    "gtest_total_shards": 0,
                    "weight": max(1, case_count),
                }
            )

    # Schedule heaviest tests first to minimize tail latency across distributed runners.
    raw_tasks.sort(key=lambda item: (-int(item["weight"]), str(item["name"])))
    for idx, task in enumerate(raw_tasks, start=1):
        task["task_id"] = idx
    return raw_tasks


def discover_vtest_tasks(
    repo_dir: str,
    batch_size: int = 12,
) -> list[dict[str, Any]]:
    """Build score batches covering all upstream vtest suites."""
    abs_repo = os.path.abspath(repo_dir)
    step = max(1, int(batch_size))
    tasks: list[dict[str, Any]] = []
    task_id = 1

    for suite in VTEST_SUITES:
        scores_dir = os.path.join(abs_repo, suite["scores_rel"])
        if not os.path.isdir(scores_dir):
            continue
        score_files = sorted(
            fname
            for fname in os.listdir(scores_dir)
            if os.path.isfile(os.path.join(scores_dir, fname))
        )
        for offset in range(0, len(score_files), step):
            batch = score_files[offset : offset + step]
            tasks.append(
                {
                    "task_id": task_id,
                    "name": f"{suite['name']}[{offset + 1}..{offset + len(batch)}]",
                    "suite": suite["name"],
                    "scores_rel": suite["scores_rel"],
                    "dpi": int(suite["dpi"]),
                    "style_rel": suite["style_rel"],
                    "gp_linked": bool(suite["gp_linked"]),
                    "scores": batch,
                }
            )
            task_id += 1

    return tasks


class QueueCoordinatorState:
    """Thread-safe dynamic work-stealing queue for utest or vtest tasks."""

    def __init__(self, suite: str, tasks: list[dict[str, Any]]) -> None:
        self._lock = threading.Lock()
        self.suite = suite
        self.total_tasks = len(tasks)
        self.pending: list[dict[str, Any]] = list(tasks)
        self.in_flight: dict[int, tuple[dict[str, Any], str, float]] = {}
        self.results: list[dict[str, Any]] = []
        self.done_event = threading.Event()
        if self.total_tasks == 0:
            self.done_event.set()

    def claim(
        self,
        worker_id: str,
        active_binaries: list[str],
        is_local: bool = False,
        cached_binaries: list[str] | None = None,
    ) -> dict[str, Any]:
        """Claim the next eligible task with binary affinity and local-small-test preference."""
        with self._lock:
            if not self.pending and not self.in_flight:
                return {"done": True}
            if not self.pending:
                return {"wait": True}

            busy_set = {b for b in active_binaries if b}
            cached_set = {b for b in (cached_binaries or []) if b}
            eligible = [
                idx
                for idx, task in enumerate(self.pending)
                if not str(task.get("binary_rel") or "") or str(task.get("binary_rel") or "") not in busy_set
            ]
            if not eligible:
                return {"wait": True}

            chosen_idx = eligible[0]
            if self.suite == "utest":
                if is_local:
                    # Run lightweight 1-3 shard binaries locally on Primary to avoid network transfer overhead.
                    chosen_idx = min(
                        eligible,
                        key=lambda i: (
                            int(self.pending[i].get("gtest_total_shards") or 1),
                            i,
                        ),
                    )
                else:
                    # Remote workers first reuse already-downloaded binaries, otherwise claim heaviest multi-shard suites.
                    cached_eligible = [
                        i for i in eligible if str(self.pending[i].get("binary_rel") or "") in cached_set
                    ]
                    if cached_eligible:
                        chosen_idx = cached_eligible[0]
                    else:
                        chosen_idx = max(
                            eligible,
                            key=lambda i: (
                                int(self.pending[i].get("gtest_total_shards") or 1),
                                -i,
                            ),
                        )

            task = self.pending.pop(chosen_idx)
            self.in_flight[int(task["task_id"])] = (task, worker_id, time.monotonic())
            return {"task": task}

    def record_result(self, payload: dict[str, Any]) -> tuple[int, int, bool]:
        """Record a completed task result and signal done_event when all tasks finish."""
        task_id = int(payload["task_id"])
        with self._lock:
            self.in_flight.pop(task_id, None)
            self.results.append(payload)
            completed = len(self.results)
            finished = completed >= self.total_tasks
            if finished:
                self.done_event.set()
            return completed, self.total_tasks, finished

    def requeue_stale(self, max_age_sec: float) -> int:
        """Re-queue tasks stuck in flight longer than max_age_sec."""
        now = time.monotonic()
        requeued = 0
        with self._lock:
            stale_ids = [
                tid
                for tid, (_, _, started) in self.in_flight.items()
                if (now - started) > max_age_sec
            ]
            for tid in stale_ids:
                task, _, _ = self.in_flight.pop(tid)
                self.pending.insert(0, task)
                requeued += 1
        return requeued


def _extract_png_tar(raw_bytes: bytes, dest_dir: str) -> int:
    """Extract only .png files from a tar stream into dest_dir."""
    if not raw_bytes:
        return 0
    os.makedirs(dest_dir, exist_ok=True)
    extracted = 0
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            base = os.path.basename(member.name)
            if not base.lower().endswith(".png"):
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            target = os.path.join(dest_dir, base)
            tmp = f"{target}.part.{threading.get_ident()}"
            with src, open(tmp, "wb") as out_fh:
                shutil.copyfileobj(src, out_fh, length=262144)
            os.replace(tmp, target)
            extracted += 1
    return extracted


def start_test_server(
    port: int,
    state: QueueCoordinatorState,
    build_dir: str = "",
    appimage_path: str = "",
    vtest_out_dir: str = "",
) -> ReusableThreadingHTTPServer:
    """Start the HTTP work-queue and artifact server on Primary."""
    zstd_exe = shutil.which("zstd") or ""
    zst_dir = tempfile.mkdtemp(prefix="dist-test-zst-") if zstd_exe else ""
    zst_lock_guard = threading.Lock()
    zst_file_locks: dict[str, threading.Lock] = {}

    def get_zstd_path(file_path: str) -> str:
        digest = hashlib.sha256(file_path.encode("utf-8")).hexdigest()[:16]
        zst_path = os.path.join(zst_dir, f"{digest}.zst")
        with zst_lock_guard:
            flock = zst_file_locks.setdefault(file_path, threading.Lock())
        with flock:
            if os.path.isfile(zst_path):
                return zst_path
            tmp_zst = f"{zst_path}.part.{threading.get_ident()}"
            res = subprocess.run(
                [zstd_exe, "-1", "-T0", "-f", "-q", file_path, "-o", tmp_zst],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0 and os.path.isfile(tmp_zst):
                os.replace(tmp_zst, zst_path)
                return zst_path
            if os.path.exists(tmp_zst):
                try:
                    os.remove(tmp_zst)
                except OSError:
                    pass
            return ""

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

        def _send_file(self, file_path: str, compress_zstd: bool = False) -> None:
            if state.done_event.is_set():
                self._send_json(410, {"done": True})
                return
            if not file_path or not os.path.isfile(file_path):
                self._send_json(404, {"error": "file not found"})
                return
            send_path = file_path
            encoding = ""
            if compress_zstd and zstd_exe and zst_dir:
                compressed = get_zstd_path(file_path)
                if compressed:
                    send_path = compressed
                    encoding = "zstd"
            size = os.path.getsize(send_path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Connection", "close")
            self.end_headers()
            with open(send_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "suite": state.suite,
                        "done": state.done_event.is_set(),
                    },
                )
                return

            if parsed.path == "/file":
                params = urllib.parse.parse_qs(parsed.query)
                rel_list = params.get("path") or []
                if not rel_list or not build_dir:
                    self._send_json(400, {"error": "missing path"})
                    return
                try:
                    full_path = _safe_join(build_dir, rel_list[0])
                except ValueError as exc:
                    self._send_json(403, {"error": str(exc)})
                    return
                want_zstd = (params.get("compress") or [""])[0] == "zstd"
                self._send_file(full_path, compress_zstd=want_zstd)
                return

            if parsed.path == "/appimage":
                self._send_file(appimage_path)
                return

            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""

            if parsed.path == "/claim":
                try:
                    req = json.loads(body.decode("utf-8")) if body else {}
                except ValueError:
                    self._send_json(400, {"error": "invalid json"})
                    return
                worker_id = str(req.get("worker_id") or "worker")
                active_bins = [str(b) for b in (req.get("active_binaries") or [])]
                cached_bins = [str(b) for b in (req.get("cached_binaries") or [])]
                is_local = bool(req.get("is_local", False))
                resp = state.claim(
                    worker_id,
                    active_bins,
                    is_local=is_local,
                    cached_binaries=cached_bins,
                )
                self._send_json(200, resp)
                return

            if parsed.path == "/upload-pngs":
                params = urllib.parse.parse_qs(parsed.query)
                suite_list = params.get("suite") or []
                if not suite_list or not vtest_out_dir:
                    self._send_json(400, {"error": "missing suite"})
                    return
                suite_name = suite_list[0]
                if suite_name not in {s["name"] for s in VTEST_SUITES}:
                    self._send_json(400, {"error": f"invalid suite: {suite_name}"})
                    return
                count = _extract_png_tar(body, os.path.join(vtest_out_dir, suite_name))
                self._send_json(200, {"ok": True, "pngs": count})
                return

            if parsed.path == "/result":
                try:
                    payload = json.loads(body.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"error": "invalid json"})
                    return
                done_cnt, total_cnt, _ = state.record_result(payload)
                status_tag = "PASS" if int(payload.get("returncode", 1)) == 0 else "FAIL"
                dur = float(payload.get("duration") or 0.0)
                print(
                    f"[{done_cnt}/{total_cnt}] {status_tag} {payload.get('name')} "
                    f"on {payload.get('worker_id')} ({dur:.1f}s)",
                    flush=True,
                )
                self._send_json(200, {"ok": True})
                return

            self._send_json(404, {"error": "not found"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ReusableThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    content_type: str = "application/json",
    timeout: float = 60.0,
) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"Connection": "close"}
        if body or method == "POST":
            headers["Content-Type"] = content_type
            headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _download_to_file(host: str, port: int, path: str, dest_path: str, make_exec: bool = False) -> None:
    """Download a binary file from Primary over HTTP atomically."""
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    tmp_path = f"{dest_path}.part.{os.getpid()}.{threading.get_ident()}"
    zst_tmp = f"{tmp_path}.zst"
    conn = http.client.HTTPConnection(host, port, timeout=20.0)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError(f"GET {path} failed with HTTP {resp.status}")
        length_header = resp.getheader("Content-Length")
        expected_len = int(length_header) if length_header and length_header.isdigit() else -1
        encoding = (resp.getheader("Content-Encoding") or "").strip().lower()
        dl_target = zst_tmp if encoding == "zstd" else tmp_path
        written = 0
        with open(dl_target, "wb") as out_fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out_fh.write(chunk)
                written += len(chunk)
        if expected_len >= 0 and written != expected_len:
            raise http.client.IncompleteRead(b"", max(0, expected_len - written))
        if encoding == "zstd":
            zstd_exe = shutil.which("zstd")
            if not zstd_exe:
                raise RuntimeError("zstd binary required to decompress response")
            res = subprocess.run(
                [zstd_exe, "-d", "-f", "-q", zst_tmp, "-o", tmp_path],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f"zstd decompress failed: {res.stderr.strip()}")
            os.remove(zst_tmp)
        if make_exec:
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, dest_path)
    except BaseException:
        for leftover in (tmp_path, zst_tmp):
            if os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
        raise
    finally:
        conn.close()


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


def _is_primary_job_finished(job_name: str) -> bool:
    """Return True if the Primary GitHub Actions job already completed."""
    if not job_name:
        return False
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
    if not repo or not run_id or not attempt or not shutil.which("gh"):
        return False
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
        return False

    all_jobs: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for page in raw:
            if isinstance(page, dict):
                all_jobs.extend(page.get("jobs") or [])
    elif isinstance(raw, dict):
        all_jobs.extend(raw.get("jobs") or [])

    scoped_jobs = _scope_jobs_to_current_caller(all_jobs)
    for job in sorted(scoped_jobs, key=lambda item: int(item.get("id") or 0), reverse=True):
        name = str(job.get("name") or "")
        base_name = name.rsplit(" / ", 1)[-1]
        if name != job_name and base_name != job_name:
            continue
        if job.get("status") == "completed":
            return True
        for step in job.get("steps") or []:
            if step.get("name") == "Run distributed tests" and step.get("status") == "completed":
                return True
        return False
    return False


def _wait_for_server(
    host: str,
    port: int,
    timeout_sec: float = 120.0,
    primary_job_name: str = "",
) -> bool:
    """Wait until Primary's test server responds to /health, aborting if Primary already finished."""
    deadline = time.monotonic() + timeout_sec
    last_api_check = 0.0
    while time.monotonic() < deadline:
        try:
            status, raw = _http_request(host, port, "GET", "/health", timeout=2.0)
            if status == 200:
                data = json.loads(raw.decode("utf-8"))
                if data.get("done"):
                    return False
                return True
        except (OSError, http.client.HTTPException, ValueError):
            pass

        now = time.monotonic()
        if primary_job_name and (now - last_api_check) >= 10.0:
            last_api_check = now
            if _is_primary_job_finished(primary_job_name):
                print(f"Primary job '{primary_job_name}' already completed; stopping wait.", flush=True)
                return False

        time.sleep(0.5)
    return False


def _run_utest_worker_pool(
    host: str,
    port: int,
    worker_id: str,
    build_dir: str,
    concurrency: int,
    is_local: bool,
    qt_dir: str = "",
) -> None:
    """Run local worker threads claiming and executing utest tasks from Primary."""
    abs_build = os.path.abspath(build_dir)
    env_base = _base_test_env(qt_dir)
    env_base["QT_QPA_PLATFORM"] = "minimal:enable_fonts"

    dl_guard = threading.Lock()
    dl_locks: dict[str, threading.Lock] = {}
    downloaded: set[str] = set()
    active_lock = threading.Lock()
    active_bins: set[str] = set()

    def ensure_binary(binary_rel: str) -> str:
        full_path = _safe_join(abs_build, binary_rel)
        if is_local:
            return full_path
        with dl_guard:
            bin_lock = dl_locks.setdefault(binary_rel, threading.Lock())
        with bin_lock:
            if binary_rel in downloaded and os.path.isfile(full_path):
                return full_path
            params = {"path": binary_rel}
            if shutil.which("zstd"):
                params["compress"] = "zstd"
            q = urllib.parse.urlencode(params)
            _download_to_file(host, port, f"/file?{q}", full_path, make_exec=True)
            with dl_guard:
                downloaded.add(binary_rel)
            return full_path

    def worker_loop() -> None:
        while True:
            with active_lock:
                busy_list = sorted(active_bins)
            with dl_guard:
                cached_list = sorted(downloaded)
            try:
                status, raw = _http_request(
                    host,
                    port,
                    "POST",
                    "/claim",
                    body=json.dumps(
                        {
                            "worker_id": worker_id,
                            "active_binaries": busy_list,
                            "cached_binaries": cached_list,
                            "is_local": is_local,
                        }
                    ).encode("utf-8"),
                    timeout=30.0,
                )
            except (OSError, http.client.HTTPException):
                return
            if status != 200:
                return
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("done"):
                return
            if msg.get("wait"):
                time.sleep(0.3)
                continue

            task = msg["task"]
            binary_rel = str(task.get("binary_rel") or "")
            if binary_rel:
                with active_lock:
                    active_bins.add(binary_rel)

            t0 = time.monotonic()
            returncode = 1
            output = ""
            try:
                cmd = list(task["command"])
                if binary_rel:
                    cmd[0] = ensure_binary(binary_rel)
                work_rel = str(task.get("work_rel") or ".")
                work_dir = abs_build if work_rel == "." else _safe_join(abs_build, work_rel)
                os.makedirs(work_dir, exist_ok=True)

                run_env = env_base.copy()
                total_shards = int(task.get("gtest_total_shards") or 0)
                if total_shards > 0:
                    run_env["GTEST_TOTAL_SHARDS"] = str(total_shards)
                    run_env["GTEST_SHARD_INDEX"] = str(int(task.get("gtest_shard_index") or 0))

                proc = subprocess.run(
                    cmd,
                    cwd=work_dir,
                    env=run_env,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                returncode = proc.returncode
                combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                if returncode != 0:
                    output = combined[-16000:]
                else:
                    output = combined[-2000:]
            except subprocess.TimeoutExpired:
                returncode = 124
                output = "Test timed out after 600s"
            except Exception as exc:  # noqa: BLE001
                returncode = 1
                output = f"Worker execution error: {exc}"
            finally:
                if binary_rel:
                    with active_lock:
                        active_bins.discard(binary_rel)

            duration = time.monotonic() - t0
            result_payload = {
                "task_id": task["task_id"],
                "name": task["name"],
                "base_name": task.get("base_name", task["name"]),
                "worker_id": worker_id,
                "returncode": returncode,
                "duration": round(duration, 2),
                "output": output,
            }
            try:
                _http_request(
                    host,
                    port,
                    "POST",
                    "/result",
                    body=json.dumps(result_payload).encode("utf-8"),
                    timeout=30.0,
                )
            except (OSError, http.client.HTTPException):
                return

    threads = [threading.Thread(target=worker_loop) for _ in range(max(1, concurrency))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


def _extract_appimage(appimage_path: str, extract_parent: str) -> str:
    """Extract an AppImage once and return the path to squashfs-root/AppRun."""
    os.makedirs(extract_parent, exist_ok=True)
    app_abs = os.path.abspath(appimage_path)
    os.chmod(app_abs, os.stat(app_abs).st_mode | stat.S_IXUSR)
    res = subprocess.run(
        [app_abs, "--appimage-extract"],
        cwd=extract_parent,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"AppImage extract failed: {res.stderr.strip()}")
    apprun = os.path.join(extract_parent, "squashfs-root", "AppRun")
    if not os.path.isfile(apprun):
        raise RuntimeError(f"AppRun not found after extraction at {apprun}")
    return apprun


def _pack_pngs_to_bytes(png_dir: str) -> bytes:
    """Pack all .png files in png_dir into an uncompressed tar byte buffer."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for fname in sorted(os.listdir(png_dir)):
            if not fname.lower().endswith(".png"):
                continue
            full = os.path.join(png_dir, fname)
            if os.path.isfile(full):
                tf.add(full, arcname=fname, recursive=False)
    return buf.getvalue()


def _run_vtest_worker_pool(
    host: str,
    port: int,
    worker_id: str,
    repo_dir: str,
    mscore_bin: str,
    concurrency: int,
    is_local: bool,
    local_out_dir: str = "",
) -> None:
    """Run local worker threads claiming vtest score batches and generating PNGs."""
    abs_repo = os.path.abspath(repo_dir)
    env_base = _base_test_env()
    env_base["QT_QPA_PLATFORM"] = "offscreen"
    env_base["MU_QT_QPA_PLATFORM"] = "offscreen"

    def worker_loop() -> None:
        while True:
            try:
                status, raw = _http_request(
                    host,
                    port,
                    "POST",
                    "/claim",
                    body=json.dumps({"worker_id": worker_id, "active_binaries": []}).encode("utf-8"),
                    timeout=30.0,
                )
            except (OSError, http.client.HTTPException):
                return
            if status != 200:
                return
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("done"):
                return
            if msg.get("wait"):
                time.sleep(0.3)
                continue

            task = msg["task"]
            suite_name = str(task["suite"])
            t0 = time.monotonic()
            returncode = 1
            output = ""

            with tempfile.TemporaryDirectory(prefix=f"vtest-b{task['task_id']}-") as tmp_dir:
                try:
                    scores_dir = os.path.join(abs_repo, task["scores_rel"])
                    jobs_list = []
                    for score in task["scores"]:
                        stem = os.path.splitext(score)[0]
                        jobs_list.append(
                            {
                                "in": os.path.join(scores_dir, score),
                                "out": os.path.join(tmp_dir, f"{stem}.png"),
                            }
                        )
                    job_json = os.path.join(tmp_dir, "vtestjob.json")
                    with open(job_json, "w", encoding="utf-8") as fh:
                        json.dump(jobs_list, fh)

                    cmd = [mscore_bin]
                    if task.get("style_rel"):
                        cmd.extend(["-S", os.path.join(abs_repo, task["style_rel"])])
                    cmd.extend(["-j", job_json, "-r", str(int(task["dpi"]))])
                    if task.get("gp_linked"):
                        cmd.append("--gp-linked")

                    proc = subprocess.run(
                        cmd,
                        cwd=abs_repo,
                        env=env_base,
                        capture_output=True,
                        text=True,
                        timeout=600,
                    )
                    returncode = proc.returncode
                    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                    output = combined[-8000:] if returncode != 0 else ""

                    if returncode == 0:
                        if is_local and local_out_dir:
                            suite_dst = os.path.join(local_out_dir, suite_name)
                            os.makedirs(suite_dst, exist_ok=True)
                            for fname in os.listdir(tmp_dir):
                                if fname.lower().endswith(".png"):
                                    shutil.move(os.path.join(tmp_dir, fname), os.path.join(suite_dst, fname))
                        else:
                            tar_bytes = _pack_pngs_to_bytes(tmp_dir)
                            q = urllib.parse.urlencode({"suite": suite_name, "task_id": str(task["task_id"])})
                            up_status, _ = _http_request(
                                host,
                                port,
                                "POST",
                                f"/upload-pngs?{q}",
                                body=tar_bytes,
                                content_type="application/x-tar",
                                timeout=120.0,
                            )
                            if up_status != 200:
                                returncode = 1
                                output = f"PNG upload failed with HTTP {up_status}"
                except subprocess.TimeoutExpired:
                    returncode = 124
                    output = "vtest batch timed out after 600s"
                except Exception as exc:  # noqa: BLE001
                    returncode = 1
                    output = f"vtest worker error: {exc}"

            duration = time.monotonic() - t0
            result_payload = {
                "task_id": task["task_id"],
                "name": task["name"],
                "worker_id": worker_id,
                "returncode": returncode,
                "duration": round(duration, 2),
                "output": output,
            }
            try:
                _http_request(
                    host,
                    port,
                    "POST",
                    "/result",
                    body=json.dumps(result_payload).encode("utf-8"),
                    timeout=30.0,
                )
            except (OSError, http.client.HTTPException):
                return

    threads = [threading.Thread(target=worker_loop) for _ in range(max(1, concurrency))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


def _compare_single_png(
    ref_file: str,
    cur_file: str,
    out_dir: str,
    file_stem: str,
    gen_gif: bool,
) -> tuple[str, bool]:
    """Compare one PNG pair with byte-equality fast path and ImageMagick diff on mismatch."""
    with open(ref_file, "rb") as fh_ref, open(cur_file, "rb") as fh_cur:
        if fh_ref.read() == fh_cur.read():
            return file_stem, False

    diff_png = os.path.join(out_dir, f"{file_stem}.diff.png")
    res = subprocess.run(
        ["compare", "-metric", "AE", "-fuzz", "0.0%", ref_file, cur_file, diff_png],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        if os.path.exists(diff_png):
            os.remove(diff_png)
        return file_stem, False

    shutil.copy2(ref_file, os.path.join(out_dir, f"{file_stem}.ref.png"))
    shutil.copy2(cur_file, os.path.join(out_dir, f"{file_stem}.png"))
    if gen_gif:
        diff_gif = os.path.join(out_dir, f"{file_stem}.diff.gif")
        subprocess.run(
            ["convert", "-delay", "80", "-loop", "0", cur_file, ref_file, diff_gif],
            capture_output=True,
        )
    return file_stem, True


def compare_vtest_suites(
    current_root: str,
    reference_root: str,
    output_root: str,
    style_css_path: str = "",
    gen_gif: bool = True,
    workers: int | None = None,
) -> dict[str, Any]:
    """Compare all generated vtest PNG suites against reference PNGs in parallel."""
    max_workers = workers or max(2, os.cpu_count() or 4)
    os.makedirs(output_root, exist_ok=True)
    summary: dict[str, Any] = {
        "total_compared": 0,
        "total_diffs": 0,
        "suites": {},
    }

    for suite in VTEST_SUITES:
        sname = suite["name"]
        cur_dir = os.path.join(current_root, sname)
        ref_dir = os.path.join(reference_root, sname)
        out_dir = os.path.join(output_root, sname)

        cur_pngs = {
            f for f in (os.listdir(cur_dir) if os.path.isdir(cur_dir) else []) if f.lower().endswith(".png")
        }
        ref_pngs = {
            f for f in (os.listdir(ref_dir) if os.path.isdir(ref_dir) else []) if f.lower().endswith(".png")
        }
        common = sorted(cur_pngs & ref_pngs)
        missing_in_cur = sorted(ref_pngs - cur_pngs)
        added_in_cur = sorted(cur_pngs - ref_pngs)

        if os.path.isdir(out_dir):
            shutil.rmtree(out_dir)
        os.makedirs(out_dir, exist_ok=True)

        diff_names: list[str] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    _compare_single_png,
                    os.path.join(ref_dir, fname),
                    os.path.join(cur_dir, fname),
                    out_dir,
                    fname[:-4],
                    gen_gif,
                )
                for fname in common
            ]
            for fut in concurrent.futures.as_completed(futures):
                stem, is_diff = fut.result()
                if is_diff:
                    diff_names.append(stem)

        diff_names.sort()
        if diff_names:
            if style_css_path and os.path.isfile(style_css_path):
                shutil.copy2(style_css_path, os.path.join(out_dir, "style.css"))
            html_lines = [
                "<html>",
                "  <head>",
                '   <link rel="stylesheet" type="text/css" href="style.css">',
                "  </head>",
                "  <body>",
                '    <div id="topbar">',
                "      <span>Reference</span>",
                "      <span>Current</span>",
                "      <span>Diff</span>",
                "    </div>",
                '    <div id="topmargin"></div>',
            ]
            for diff_name in diff_names:
                html_lines.extend(
                    [
                        f'    <h2 id="{diff_name}">{diff_name} <a class="toc-anchor" href="#{diff_name}">#</a></h2>',
                        "    <div>",
                        f'      <img src="{diff_name}.ref.png">',
                        f'      <img src="{diff_name}.png">',
                        f'      <img src="{diff_name}.diff.png">',
                        f'      <img src="{diff_name}.diff.gif">',
                        "    </div>",
                    ]
                )
            html_lines.extend(["  </body>", "</html>", ""])
            with open(os.path.join(out_dir, "vtest_compare.html"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(html_lines))
        else:
            shutil.rmtree(out_dir, ignore_errors=True)

        summary["total_compared"] += len(common)
        summary["total_diffs"] += len(diff_names)
        summary["suites"][sname] = {
            "compared": len(common),
            "diffs": diff_names,
            "missing_in_current": missing_in_cur,
            "added_in_current": added_in_cur,
        }

    return summary


def pack_vtest_pngs(vtest_out_dir: str, archive_path: str) -> int:
    """Archive all generated vtest PNG suites into a gzip-compressed tarball."""
    os.makedirs(os.path.dirname(os.path.abspath(archive_path)), exist_ok=True)
    tmp_path = archive_path + ".tmp"
    count = 0
    with tarfile.open(tmp_path, mode="w:gz", compresslevel=3) as tf:
        for suite in VTEST_SUITES:
            sname = suite["name"]
            suite_dir = os.path.join(vtest_out_dir, sname)
            if not os.path.isdir(suite_dir):
                continue
            for fname in sorted(os.listdir(suite_dir)):
                if not fname.lower().endswith(".png"):
                    continue
                full = os.path.join(suite_dir, fname)
                if os.path.isfile(full):
                    tf.add(full, arcname=f"{sname}/{fname}", recursive=False)
                    count += 1
    os.replace(tmp_path, archive_path)
    return count


def _append_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")


def _write_github_env(key: str, value: str) -> None:
    env_path = os.environ.get("GITHUB_ENV")
    if not env_path:
        return
    with open(env_path, "a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def _run_utest_coordinator(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    tasks = discover_utest_tasks(
        build_dir=args.build_dir,
        test_regex=args.test_regex,
        max_gtest_shards=args.max_gtest_shards,
        qt_dir=args.qt_dir,
    )
    print(f"Discovered {len(tasks)} distributed utest tasks (regex={args.test_regex or '*'})", flush=True)
    if not tasks:
        print("::warning::No unit tests matched.", flush=True)
        return 0

    state = QueueCoordinatorState("utest", tasks)
    server = start_test_server(port=args.port, state=state, build_dir=args.build_dir)
    try:
        _run_utest_worker_pool(
            host="127.0.0.1",
            port=args.port,
            worker_id=args.worker_id,
            build_dir=args.build_dir,
            concurrency=args.concurrency,
            is_local=True,
            qt_dir=args.qt_dir,
        )
        while not state.done_event.wait(timeout=1.0):
            state.requeue_stale(max_age_sec=630.0)
        # Allow workers to observe done=True cleanly before shutting down.
        time.sleep(1.5)
    finally:
        server.shutdown()
        server.server_close()

    elapsed = time.monotonic() - t0
    passed = [r for r in state.results if int(r.get("returncode", 1)) == 0]
    failed = [r for r in state.results if int(r.get("returncode", 1)) != 0]

    slowest = sorted(state.results, key=lambda r: -float(r.get("duration") or 0.0))[:10]
    lines = [
        "### Distributed Unit Tests (`utest`)",
        f"- **Tasks**: `{len(passed)}/{len(state.results)}` passed, `{len(failed)}` failed in `{elapsed:.1f}s`",
        "",
        "| Slowest Tasks | Worker | Duration | Status |",
        "| :--- | :--- | ---: | :--- |",
    ]
    for item in slowest:
        st = "PASS" if int(item.get("returncode", 1)) == 0 else "FAIL"
        lines.append(
            f"| `{item['name']}` | `{item['worker_id']}` | `{float(item['duration']):.1f}s` | {st} |"
        )

    if failed:
        lines.append("")
        lines.append("#### Failed Tasks")
        for item in failed:
            lines.append(f"- `{item['name']}` (exit `{item['returncode']}`, worker `{item['worker_id']}`)")
            print(f"::group::FAIL {item['name']} (exit {item['returncode']})", flush=True)
            print(item.get("output") or "(no output)", flush=True)
            print("::endgroup::", flush=True)

    _append_step_summary("\n".join(lines))
    print(f"utest finished: {len(passed)}/{len(state.results)} passed, {len(failed)} failed in {elapsed:.1f}s", flush=True)
    return 0 if not failed else 1


def _run_vtest_coordinator(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    tasks = discover_vtest_tasks(repo_dir=args.repo_dir, batch_size=args.batch_size)
    print(f"Discovered {len(tasks)} distributed vtest score batches", flush=True)
    if not tasks:
        print("::error::No vtest score files found", file=sys.stderr)
        return 1

    os.makedirs(args.vtest_out_dir, exist_ok=True)
    state = QueueCoordinatorState("vtest", tasks)
    server = start_test_server(
        port=args.port,
        state=state,
        appimage_path=args.appimage,
        vtest_out_dir=args.vtest_out_dir,
    )

    try:
        with tempfile.TemporaryDirectory(prefix="vtest-primary-app-") as app_tmp:
            mscore_bin = _extract_appimage(args.appimage, app_tmp)
            _run_vtest_worker_pool(
                host="127.0.0.1",
                port=args.port,
                worker_id=args.worker_id,
                repo_dir=args.repo_dir,
                mscore_bin=mscore_bin,
                concurrency=args.concurrency,
                is_local=True,
                local_out_dir=args.vtest_out_dir,
            )
            while not state.done_event.wait(timeout=1.0):
                state.requeue_stale(max_age_sec=630.0)
            time.sleep(1.5)
    finally:
        server.shutdown()
        server.server_close()

    gen_elapsed = time.monotonic() - t0
    failed = [r for r in state.results if int(r.get("returncode", 1)) != 0]
    if failed:
        for item in failed:
            print(f"::group::FAIL vtest batch {item['name']}", flush=True)
            print(item.get("output") or "(no output)", flush=True)
            print("::endgroup::", flush=True)
        print(f"::error::{len(failed)} vtest PNG generation batches failed", file=sys.stderr)
        return 1

    png_count = 0
    for suite in VTEST_SUITES:
        sdir = os.path.join(args.vtest_out_dir, suite["name"])
        if os.path.isdir(sdir):
            png_count += sum(1 for f in os.listdir(sdir) if f.lower().endswith(".png"))

    print(f"Generated {png_count} vtest PNGs across {len(tasks)} batches in {gen_elapsed:.1f}s", flush=True)

    if args.pack_out:
        packed = pack_vtest_pngs(args.vtest_out_dir, args.pack_out)
        size_mb = os.path.getsize(args.pack_out) / (1024 * 1024)
        print(f"Packed {packed} vtest PNGs to {args.pack_out} ({size_mb:.1f} MiB)", flush=True)

    summary_lines = [
        "### Distributed Visual Tests (`vtest`)",
        f"- **PNG Generation**: `{png_count}` PNGs across `{len(tasks)}` batches in `{gen_elapsed:.1f}s`",
    ]

    if args.reference_dir and os.path.isdir(args.reference_dir):
        cmp_t0 = time.monotonic()
        style_css = os.path.join(os.path.abspath(args.repo_dir), "vtest", "style.css")
        cmp_res = compare_vtest_suites(
            current_root=args.vtest_out_dir,
            reference_root=args.reference_dir,
            output_root=args.compare_out_dir,
            style_css_path=style_css,
            gen_gif=True,
        )
        cmp_elapsed = time.monotonic() - cmp_t0
        total_diffs = int(cmp_res["total_diffs"])
        _write_github_env("VTEST_DIFF_FOUND", "true" if total_diffs > 0 else "false")
        _write_github_env("VTEST_DIFF_COUNT", str(total_diffs))
        print(
            f"VTest comparison finished in {cmp_elapsed:.2f}s: "
            f"{cmp_res['total_compared']} compared, {total_diffs} visual diffs",
            flush=True,
        )
        summary_lines.append(
            f"- **Comparison**: `{cmp_res['total_compared']}` PNGs compared in `{cmp_elapsed:.2f}s` — "
            f"**`{total_diffs}` visual diff(s)**"
        )
        for sname, sdata in cmp_res["suites"].items():
            summary_lines.append(
                f"  - `{sname}`: `{sdata['compared']}` compared, `{len(sdata['diffs'])}` diffs, "
                f"`{len(sdata['added_in_current'])}` added, `{len(sdata['missing_in_current'])}` missing"
            )
            if sdata["diffs"]:
                preview = ", ".join(f"`{d}`" for d in sdata["diffs"][:20])
                if len(sdata["diffs"]) > 20:
                    preview += f" (+{len(sdata['diffs']) - 20} more)"
                summary_lines.append(f"    - Diffs: {preview}")

    _append_step_summary("\n".join(summary_lines))
    return 0


def _run_worker(args: argparse.Namespace) -> int:
    if not args.primary_ip:
        print("::error::--primary-ip is required for worker role", file=sys.stderr)
        return 1
    job_label = f", job '{args.primary_job_name}'" if args.primary_job_name else ""
    print(f"Connecting to Primary test server at {args.primary_ip}:{args.port}{job_label} ({args.suite})...", flush=True)
    if not _wait_for_server(
        args.primary_ip,
        args.port,
        timeout_sec=args.wait_timeout,
        primary_job_name=args.primary_job_name,
    ):
        print(
            f"Primary test server ({args.primary_ip}:{args.port}{job_label}) did not accept tasks "
            "(already completed or unavailable); exiting.",
            flush=True,
        )
        return 0

    if args.suite == "utest":
        _run_utest_worker_pool(
            host=args.primary_ip,
            port=args.port,
            worker_id=args.worker_id,
            build_dir=args.build_dir,
            concurrency=args.concurrency,
            is_local=False,
            qt_dir=args.qt_dir,
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="vtest-worker-app-") as app_tmp:
        appimage_dst = os.path.join(app_tmp, "MuseScore-Studio-vtest.AppImage")
        t0 = time.monotonic()
        try:
            _download_to_file(args.primary_ip, args.port, "/appimage", appimage_dst, make_exec=True)
        except (OSError, http.client.HTTPException, RuntimeError) as exc:
            print(
                f"Primary test server ({args.primary_ip}:{args.port}{job_label}) stopped during AppImage download ({exc}); "
                "all vtest tasks likely already completed — exiting cleanly.",
                flush=True,
            )
            return 0
        mscore_bin = _extract_appimage(appimage_dst, app_tmp)
        print(f"Fetched and extracted vtest AppImage in {time.monotonic() - t0:.2f}s", flush=True)
        _run_vtest_worker_pool(
            host=args.primary_ip,
            port=args.port,
            worker_id=args.worker_id,
            repo_dir=args.repo_dir,
            mscore_bin=mscore_bin,
            concurrency=args.concurrency,
            is_local=False,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Distributed MuseScore utest and vtest runner.")
    parser.add_argument("--suite", required=True, choices=["utest", "vtest"])
    parser.add_argument("--role", required=True, choices=["coordinator", "worker"])
    parser.add_argument("--port", type=int, default=31266)
    parser.add_argument("--primary-ip", default="")
    parser.add_argument("--primary-job-name", default="")
    parser.add_argument("--worker-id", default="node-1")
    parser.add_argument("--concurrency", type=int, default=max(1, os.cpu_count() or 4))
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--build-dir", default="build.debug")
    parser.add_argument("--qt-dir", default="")
    parser.add_argument("--test-regex", default="")
    parser.add_argument("--max-gtest-shards", type=int, default=8)
    parser.add_argument("--appimage", default="")
    parser.add_argument("--vtest-out-dir", default="vtest_current")
    parser.add_argument("--reference-dir", default="")
    parser.add_argument("--compare-out-dir", default="comparison")
    parser.add_argument("--pack-out", default="")
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--wait-timeout", type=float, default=600.0)
    args = parser.parse_args(argv)

    if args.role == "worker":
        return _run_worker(args)
    if args.suite == "utest":
        return _run_utest_coordinator(args)
    return _run_vtest_coordinator(args)


if __name__ == "__main__":
    sys.exit(main())
