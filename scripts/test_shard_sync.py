#!/usr/bin/env python3
"""Unit tests for scripts/shard_sync.py."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shard_sync  # noqa: E402


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestShardSync(unittest.TestCase):
    def test_safe_target_path_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = shard_sync.safe_target_path(tmp, "muse/ui/muse_ui.lib")
            self.assertTrue(ok.endswith(os.path.join("muse", "ui", "muse_ui.lib")))
            with self.assertRaises(ValueError):
                shard_sync.safe_target_path(tmp, "../escape.lib")
            with self.assertRaises(ValueError):
                shard_sync.safe_target_path(tmp, "a/../../escape.lib")

    def test_end_to_end_libs_and_cache_delta_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            primary_build = os.path.join(tmp, "p_build")
            primary_fb = os.path.join(tmp, "p_fbuild")
            primary_qml = os.path.join(tmp, "p_qml")
            os.makedirs(primary_build)
            os.makedirs(primary_fb)
            os.makedirs(primary_qml)

            # Pre-existing cache entry on Primary must not be overwritten.
            existing_primary = os.path.join(primary_fb, "existing.obj")
            with open(existing_primary, "wb") as fh:
                fh.write(b"primary-version")

            sec_build = os.path.join(tmp, "s2_build")
            sec_fb = os.path.join(tmp, "s2_fbuild")
            sec_qml = os.path.join(tmp, "s2_qml")
            os.makedirs(os.path.join(sec_build, "muse", "ui"))
            os.makedirs(sec_fb)
            os.makedirs(sec_qml)

            with open(os.path.join(sec_fb, "existing.obj"), "wb") as fh:
                fh.write(b"secondary-old")
            snap_path = os.path.join(tmp, "snap.json")
            shard_sync.snapshot_cache(sec_fb, sec_qml, snap_path)

            # Simulate new .lib and new cache entries created during FBuild on Shard 2.
            lib_path = os.path.join(sec_build, "muse", "ui", "muse_ui.lib")
            with open(lib_path, "wb") as fh:
                fh.write(b"LIBDATA-1234567890")
            with open(os.path.join(sec_fb, "new_entry.obj"), "wb") as fh:
                fh.write(b"new-fbuild-cache")
            with open(os.path.join(sec_qml, "new.meta.json"), "wb") as fh:
                fh.write(b'{"ok":true}')

            manifest_path = os.path.join(tmp, "manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as fh:
                json.dump({"shard_index": 2, "shard_count": 2, "libraries": [lib_path]}, fh)

            libs_done = os.path.join(tmp, "libs.done")
            cache_done = os.path.join(tmp, "cache.done")
            port = _free_tcp_port()
            state = shard_sync.SyncState(
                expected_shards=1,
                libs_done_file=libs_done,
                cache_done_file=cache_done,
            )
            server = shard_sync.start_sync_server(
                port=port,
                build_dir=primary_build,
                fbuild_cache_dir=primary_fb,
                qmlcache_dir=primary_qml,
                state=state,
            )
            try:
                resp_libs = shard_sync.send_libs(
                    primary_ip="127.0.0.1",
                    port=port,
                    shard_idx=2,
                    manifest_path=manifest_path,
                    build_dir=sec_build,
                    retry_sec=5.0,
                )
                self.assertTrue(resp_libs["ok"])
                self.assertTrue(resp_libs["complete"])
                self.assertTrue(shard_sync.wait_for_marker(libs_done, timeout_sec=5.0))

                got_lib = os.path.join(primary_build, "muse", "ui", "muse_ui.lib")
                with open(got_lib, "rb") as fh:
                    self.assertEqual(fh.read(), b"LIBDATA-1234567890")

                resp_cache = shard_sync.send_cache_delta(
                    primary_ip="127.0.0.1",
                    port=port,
                    shard_idx=2,
                    snapshot_path=snap_path,
                    fbuild_cache_dir=sec_fb,
                    qmlcache_dir=sec_qml,
                    retry_sec=5.0,
                )
                self.assertTrue(resp_cache["ok"])
                self.assertEqual(resp_cache["files"], 2)
                self.assertTrue(shard_sync.wait_for_marker(cache_done, timeout_sec=5.0))

                with open(os.path.join(primary_fb, "new_entry.obj"), "rb") as fh:
                    self.assertEqual(fh.read(), b"new-fbuild-cache")
                with open(os.path.join(primary_qml, "new.meta.json"), "rb") as fh:
                    self.assertEqual(fh.read(), b'{"ok":true}')
                # Existing file on Primary stayed untouched.
                with open(existing_primary, "rb") as fh:
                    self.assertEqual(fh.read(), b"primary-version")
            finally:
                shard_sync.send_shutdown(port)
                server.server_close()

    def test_wait_for_primary_done_via_control_port(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            port = _free_tcp_port()
            state = shard_sync.SyncState(expected_shards=0)
            server = shard_sync.start_sync_server(
                port=port,
                build_dir=tmp,
                fbuild_cache_dir=tmp,
                qmlcache_dir=tmp,
                state=state,
            )
            try:
                status0 = shard_sync.query_primary_status("127.0.0.1", port)
                self.assertEqual(status0, {"ok": True, "done": False})

                def signal_later() -> None:
                    shard_sync.time.sleep(0.15)
                    shard_sync.send_mark_done(port)

                t = threading.Thread(target=signal_later, daemon=True)
                t.start()
                reason = shard_sync.wait_for_primary_done(
                    primary_ip="127.0.0.1",
                    port=port,
                    poll_sec=0.05,
                    timeout_sec=5.0,
                )
                t.join(timeout=2.0)
                self.assertEqual(reason, "done:control_done")
            finally:
                shard_sync.send_shutdown(port)
                server.server_close()

    def test_wait_for_primary_done_tolerates_transient_poll_blips(self) -> None:
        from unittest import mock

        responses = [
            {"ok": True, "done": False},
            None,
            None,
            {"ok": True, "done": False},
            {"ok": True, "done": True},
        ]
        with mock.patch("shard_sync.query_primary_status", side_effect=responses):
            reason = shard_sync.wait_for_primary_done(
                primary_ip="127.0.0.1",
                port=31265,
                poll_sec=0.01,
                timeout_sec=2.0,
            )
        self.assertEqual(reason, "done:control_done")

    def test_send_libs_gzip_fallback_when_zstd_missing(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            primary_build = os.path.join(tmp, "p_build")
            sec_build = os.path.join(tmp, "s2_build")
            os.makedirs(primary_build)
            os.makedirs(os.path.join(sec_build, "lib"))
            lib_path = os.path.join(sec_build, "lib", "libsample.a")
            payload = b"ARCHIVE-DATA" * 1024
            with open(lib_path, "wb") as fh:
                fh.write(payload)

            manifest_path = os.path.join(tmp, "manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as fh:
                json.dump({"shard_index": 2, "shard_count": 2, "libraries": [lib_path]}, fh)

            port = _free_tcp_port()
            state = shard_sync.SyncState(expected_shards=1)
            server = shard_sync.start_sync_server(
                port=port,
                build_dir=primary_build,
                fbuild_cache_dir="",
                qmlcache_dir="",
                state=state,
            )
            try:
                with mock.patch("shard_sync.shutil.which", return_value=None):
                    resp = shard_sync.send_libs(
                        primary_ip="127.0.0.1",
                        port=port,
                        shard_idx=2,
                        manifest_path=manifest_path,
                        build_dir=sec_build,
                        retry_sec=5.0,
                    )
                self.assertTrue(resp["ok"])
                with open(os.path.join(primary_build, "lib", "libsample.a"), "rb") as fh:
                    self.assertEqual(fh.read(), payload)
            finally:
                shard_sync.send_shutdown(port)
                server.server_close()

    def test_check_github_build_done_ignores_completed_earlier_caller_workflow(self) -> None:
        from unittest import mock

        pages = [
            {
                "jobs": [
                    {
                        "id": 100,
                        "name": "Windows / node (05/20)",
                        "status": "completed",
                        "conclusion": "success",
                        "runner_name": "GitHub Actions 105",
                        "steps": [],
                    }
                ]
            },
            {
                "jobs": [
                    {
                        "id": 200,
                        "name": "Linux / node (05/20)",
                        "status": "in_progress",
                        "conclusion": None,
                        "runner_name": "GitHub Actions 205",
                        "steps": [{"name": "Restore Qt cache", "status": "in_progress"}],
                    },
                    {
                        "id": 201,
                        "name": "Linux / node (11/20)",
                        "status": "in_progress",
                        "conclusion": None,
                        "runner_name": "GitHub Actions 211",
                        "steps": [],
                    },
                ]
            },
        ]
        env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_NAME": "GitHub Actions 211",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("shard_sync.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("shard_sync.subprocess.check_output", return_value=json.dumps(pages)),
        ):
            state = shard_sync.check_github_build_done("node (05/20)", "Configure and build with FASTBuild")
        self.assertEqual(state, "running")

    def test_check_failed_secondary_jobs_ignores_failed_earlier_caller_workflow(self) -> None:
        from unittest import mock

        payload = {
            "jobs": [
                {
                    "id": 100,
                    "name": "Windows x64 / node (03/20)",
                    "status": "completed",
                    "conclusion": "failure",
                    "runner_name": "GitHub Actions 103",
                },
                {
                    "id": 200,
                    "name": "Linux x64 / node (01/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 201",
                },
                {
                    "id": 201,
                    "name": "Linux x64 / node (03/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 203",
                },
            ]
        }
        env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_NAME": "GitHub Actions 201",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("shard_sync.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("shard_sync.subprocess.check_output", return_value=json.dumps(payload)),
        ):
            failure = shard_sync.check_failed_secondary_jobs(["node (03/20)"])
        self.assertIsNone(failure)


if __name__ == "__main__":
    unittest.main()

