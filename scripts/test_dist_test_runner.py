#!/usr/bin/env python3
"""Unit tests for dist_test_runner.py."""

from __future__ import annotations

import os
import stat
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dist_test_runner as dtr  # noqa: E402


class DistTestRunnerTests(unittest.TestCase):
    def test_queue_avoids_same_binary_collision_on_single_worker(self) -> None:
        tasks = [
            {"task_id": 1, "name": "eng [1/2]", "binary_rel": "bin/engraving_tests"},
            {"task_id": 2, "name": "eng [2/2]", "binary_rel": "bin/engraving_tests"},
            {"task_id": 3, "name": "not", "binary_rel": "bin/notation_tests"},
        ]
        state = dtr.QueueCoordinatorState("utest", tasks)

        r1 = state.claim("node-1", [])
        self.assertEqual(r1["task"]["task_id"], 1)

        # While engraving_tests is active on node-1, node-1 must skip task 2 and claim task 3.
        r2 = state.claim("node-1", ["bin/engraving_tests"])
        self.assertEqual(r2["task"]["task_id"], 3)

        # Now only task 2 (engraving_tests) remains, so node-1 must wait while node-2 can claim it.
        r3 = state.claim("node-1", ["bin/engraving_tests", "bin/notation_tests"])
        self.assertTrue(r3.get("wait"))

        r4 = state.claim("node-2", [])
        self.assertEqual(r4["task"]["task_id"], 2)

    def test_distributed_utest_worker_downloads_binary_and_runs_shards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            coord_build = os.path.join(tmp, "coord_build")
            worker_build = os.path.join(tmp, "worker_build")
            os.makedirs(os.path.join(coord_build, "bin"), exist_ok=True)
            os.makedirs(worker_build, exist_ok=True)

            fake_bin = os.path.join(coord_build, "bin", "sample_tests")
            with open(fake_bin, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!{sys.executable}
import os, sys
idx = os.environ.get("GTEST_SHARD_INDEX", "-1")
tot = os.environ.get("GTEST_TOTAL_SHARDS", "0")
print(f"RAN shard={{idx}}/{{tot}}")
sys.exit(0 if idx != "1" else 0)
"""
                )
            os.chmod(fake_bin, os.stat(fake_bin).st_mode | stat.S_IXUSR)

            tasks = [
                {
                    "task_id": 1,
                    "name": "sample [1/2]",
                    "base_name": "sample",
                    "command": [fake_bin],
                    "binary_rel": "bin/sample_tests",
                    "work_rel": ".",
                    "gtest_shard_index": 0,
                    "gtest_total_shards": 2,
                },
                {
                    "task_id": 2,
                    "name": "sample [2/2]",
                    "base_name": "sample",
                    "command": [fake_bin],
                    "binary_rel": "bin/sample_tests",
                    "work_rel": ".",
                    "gtest_shard_index": 1,
                    "gtest_total_shards": 2,
                },
            ]
            state = dtr.QueueCoordinatorState("utest", tasks)
            server = dtr.start_test_server(port=0, state=state, build_dir=coord_build)
            port = server.server_address[1]
            try:
                worker_thread = threading.Thread(
                    target=dtr._run_utest_worker_pool,
                    args=("127.0.0.1", port, "node-2", worker_build, 2, False, ""),
                )
                worker_thread.start()
                self.assertTrue(state.done_event.wait(timeout=15.0))
                worker_thread.join(timeout=5.0)
            finally:
                server.shutdown()
                server.server_close()

            self.assertEqual(len(state.results), 2)
            for res in state.results:
                self.assertEqual(res["returncode"], 0, msg=res)
                self.assertIn("RAN shard=", res["output"])
            self.assertTrue(os.path.isfile(os.path.join(worker_build, "bin", "sample_tests")))

    def test_discover_vtest_tasks_and_pack_pngs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scores_dir = os.path.join(tmp, "vtest", "scores")
            small_dir = os.path.join(tmp, "vtest", "scores_small")
            os.makedirs(scores_dir)
            os.makedirs(small_dir)
            for i in range(5):
                with open(os.path.join(scores_dir, f"s{i}.mscx"), "w", encoding="utf-8") as fh:
                    fh.write("x")
            with open(os.path.join(small_dir, "tiny.mscx"), "w", encoding="utf-8") as fh:
                fh.write("x")

            tasks = dtr.discover_vtest_tasks(tmp, batch_size=2)
            self.assertEqual(len(tasks), 4)
            self.assertEqual(tasks[0]["suite"], "pngs")
            self.assertEqual(len(tasks[0]["scores"]), 2)
            self.assertEqual(tasks[2]["scores"], ["s4.mscx"])
            self.assertEqual(tasks[3]["suite"], "pngs_small")
            self.assertEqual(tasks[3]["dpi"], 460)

            out_dir = os.path.join(tmp, "vtest_out")
            os.makedirs(os.path.join(out_dir, "pngs"))
            with open(os.path.join(out_dir, "pngs", "s0-1.png"), "wb") as fh:
                fh.write(b"PNGDATA")
            with open(os.path.join(out_dir, "pngs", "convert.log"), "w", encoding="utf-8") as fh:
                fh.write("ignore me")

            archive = os.path.join(tmp, "vtest-reference-pngs.tar.gz")
            packed = dtr.pack_vtest_pngs(out_dir, archive)
            self.assertEqual(packed, 1)
            with tarfile.open(archive, mode="r:gz") as tf:
                self.assertEqual(tf.getnames(), ["pngs/s0-1.png"])

    def test_compare_vtest_suites_fast_path_and_diff_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_root = os.path.join(tmp, "ref")
            cur_root = os.path.join(tmp, "cur")
            out_root = os.path.join(tmp, "cmp")
            css_path = os.path.join(tmp, "style.css")
            with open(css_path, "w", encoding="utf-8") as fh:
                fh.write("body { color: black; }\n")

            os.makedirs(os.path.join(ref_root, "pngs"))
            os.makedirs(os.path.join(cur_root, "pngs"))
            with open(os.path.join(ref_root, "pngs", "same-1.png"), "wb") as fh:
                fh.write(b"IDENTICAL")
            with open(os.path.join(cur_root, "pngs", "same-1.png"), "wb") as fh:
                fh.write(b"IDENTICAL")
            with open(os.path.join(ref_root, "pngs", "diff-1.png"), "wb") as fh:
                fh.write(b"OLD_PIXELS")
            with open(os.path.join(cur_root, "pngs", "diff-1.png"), "wb") as fh:
                fh.write(b"NEW_PIXELS")

            def fake_run(cmd: list[str], **kwargs: object) -> mock.Mock:
                res = mock.Mock()
                if cmd[0] == "compare":
                    with open(cmd[-1], "wb") as dfh:
                        dfh.write(b"DIFFPNG")
                    res.returncode = 1
                else:
                    with open(cmd[-1], "wb") as gfh:
                        gfh.write(b"DIFFGIF")
                    res.returncode = 0
                return res

            with mock.patch("dist_test_runner.subprocess.run", side_effect=fake_run) as mock_run:
                summary = dtr.compare_vtest_suites(
                    current_root=cur_root,
                    reference_root=ref_root,
                    output_root=out_root,
                    style_css_path=css_path,
                    gen_gif=True,
                    workers=2,
                )

            self.assertEqual(summary["total_compared"], 2)
            self.assertEqual(summary["total_diffs"], 1)
            self.assertEqual(summary["suites"]["pngs"]["diffs"], ["diff-1"])
            # Byte-identical same-1.png should skip ImageMagick completely (only 1 compare + 1 convert call).
            self.assertEqual(mock_run.call_count, 2)
            html_path = os.path.join(out_root, "pngs", "vtest_compare.html")
            self.assertTrue(os.path.isfile(html_path))
            with open(html_path, "r", encoding="utf-8") as fh:
                html = fh.read()
            self.assertIn("diff-1.diff.png", html)
            self.assertIn("diff-1.diff.gif", html)

    def test_download_to_file_rejects_truncated_body(self) -> None:
        import http.client
        import socket
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = int(srv.getsockname()[1])
        srv.listen(1)

        def serve_truncated() -> None:
            conn, _ = srv.accept()
            try:
                conn.recv(4096)
                header = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/octet-stream\r\n"
                    b"Content-Length: 1000\r\n"
                    b"Connection: close\r\n\r\n"
                )
                conn.sendall(header + (b"A" * 100))
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=serve_truncated, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, "truncated.AppImage")
            with self.assertRaises(http.client.IncompleteRead):
                dtr._download_to_file("127.0.0.1", port, "/appimage", dst, make_exec=True)
            self.assertFalse(os.path.exists(dst))
        t.join(timeout=2.0)

    def test_zstd_compressed_file_transfer(self) -> None:
        import shutil
        import socket

        if not shutil.which("zstd"):
            self.skipTest("zstd not installed")

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "build")
            os.makedirs(src_dir)
            payload = (b"ELF-DEBUG-SYMBOL-DATA-0123456789ABCDEF" * 4096)
            src_file = os.path.join(src_dir, "demo_tests")
            with open(src_file, "wb") as fh:
                fh.write(payload)

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = int(s.getsockname()[1])

            state = dtr.QueueCoordinatorState("utest", [{"task_id": 0, "name": "demo"}])
            server = dtr.start_test_server(port=port, state=state, build_dir=src_dir)
            try:
                dst = os.path.join(tmp, "out", "demo_tests")
                dtr._download_to_file(
                    "127.0.0.1",
                    port,
                    "/file?path=demo_tests&compress=zstd",
                    dst,
                    make_exec=True,
                )
                with open(dst, "rb") as fh:
                    self.assertEqual(fh.read(), payload)
                self.assertTrue(os.access(dst, os.X_OK))
            finally:
                server.shutdown()
                server.server_close()

    def test_utest_claim_affinity_and_local_preference(self) -> None:
        tasks = [
            {"task_id": 0, "binary_rel": "heavy_tests", "gtest_total_shards": 8},
            {"task_id": 1, "binary_rel": "medium_tests", "gtest_total_shards": 4},
            {"task_id": 2, "binary_rel": "tiny_tests", "gtest_total_shards": 1},
            {"task_id": 3, "binary_rel": "medium_tests", "gtest_total_shards": 4},
        ]
        state = dtr.QueueCoordinatorState("utest", tasks)

        # Primary (is_local=True) should claim the 1-shard tiny binary first.
        local_claim = state.claim("node-01", [], is_local=True)
        self.assertEqual(local_claim["task"]["task_id"], 2)

        # Remote worker with medium_tests already cached should reuse medium_tests before heavy_tests.
        cached_claim = state.claim("node-02", [], is_local=False, cached_binaries=["medium_tests"])
        self.assertEqual(cached_claim["task"]["task_id"], 1)

        # Remote worker with no cache should pick the heaviest remaining multi-shard suite.
        fresh_claim = state.claim("node-03", [], is_local=False, cached_binaries=[])
        self.assertEqual(fresh_claim["task"]["task_id"], 0)

    def test_is_primary_job_done_ignores_completed_earlier_caller_workflow(self) -> None:
        import json
        from unittest import mock

        payload = {
            "jobs": [
                {
                    "id": 100,
                    "name": "Linux / node (05/20)",
                    "status": "completed",
                    "conclusion": "success",
                    "runner_name": "GitHub Actions 105",
                    "steps": [],
                },
                {
                    "id": 200,
                    "name": "UTest / Build / node (05/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 205",
                    "steps": [{"name": "Run distributed tests", "status": "in_progress"}],
                },
                {
                    "id": 201,
                    "name": "UTest / Build / node (09/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 209",
                    "steps": [],
                },
            ]
        }
        env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_NAME": "GitHub Actions 209",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("dist_test_runner.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("dist_test_runner.subprocess.check_output", return_value=json.dumps(payload)),
        ):
            done = dtr._is_primary_job_finished("node (05/20)")
        self.assertFalse(done)


if __name__ == "__main__":
    unittest.main()

