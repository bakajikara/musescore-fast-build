#!/usr/bin/env python3
"""Unit tests for bonus_workers.py."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bonus_workers  # noqa: E402
import shard_sync  # noqa: E402


def _make_job(
    name: str,
    status: str = "in_progress",
    steps: list[tuple[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "name": name,
        "status": status,
        "steps": [
            {"name": step_name, "status": step_status}
            for step_name, step_status in (steps or [])
        ],
    }


class TestBonusWorkers(unittest.TestCase):
    def test_should_expand_nodes_only_after_wait_lane_completes(self) -> None:
        # Before macOS jobs register, stay at requested_nodes.
        self.assertEqual(
            bonus_workers.should_expand_nodes([], "macOS", 15, 20),
            15,
        )

        # While macOS still has running nodes, stay at 15.
        running_jobs = [
            _make_job("macOS / Resolve build metadata", "completed"),
            _make_job("macOS / node (1/5)", "in_progress"),
        ]
        self.assertEqual(
            bonus_workers.should_expand_nodes(running_jobs, "macOS", 15, 20),
            15,
        )

        # Once all macOS jobs completed, expand to 20.
        done_jobs = [
            _make_job("macOS / Resolve build metadata", "completed"),
            _make_job("macOS / node (1/5)", "completed"),
            _make_job("macOS / node (2/5)", "completed"),
        ]
        self.assertEqual(
            bonus_workers.should_expand_nodes(done_jobs, "macOS", 15, 20),
            20,
        )

    def test_plan_reinforcement_targets_active_linux_compiling_lane(self) -> None:
        jobs = [
            _make_job("macOS / node (1/5)", "completed"),
            _make_job("Windows / node (01/15)", "completed"),
            _make_job("Linux / Resolve build metadata", "completed"),
            _make_job(
                "Linux / node (01/15)",
                "in_progress",
                [("Configure and build with FASTBuild", "in_progress")],
            ),
            _make_job(
                "Linux / node (02/15)",
                "in_progress",
                [
                    ("Configure and build with FASTBuild", "completed"),
                    ("Help remaining coordinators as FBuildWorker", "in_progress"),
                ],
            ),
            {
                "name": "Linux / node (03/15)",
                "status": "completed",
                "steps": [
                    {"name": "Publish to rolling pre-release", "status": "completed", "conclusion": "skipped"},
                    {"name": "Prepare caches and write summary", "status": "completed", "conclusion": "skipped"},
                ],
            },
        ]
        plan = bonus_workers.plan_reinforcement(jobs, max_nodes=20, max_bonus=5)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["target_os"], "linux")
        self.assertEqual(plan["target_lane"], "Linux")
        self.assertEqual(plan["bonus_count"], 5)

    def test_plan_reinforcement_skips_lane_already_in_post_build_steps(self) -> None:
        jobs = [
            _make_job(
                "Windows / node (01/15)",
                "in_progress",
                [
                    ("Configure and build with FASTBuild", "completed"),
                    ("Publish rolling pre-release assets", "in_progress"),
                ],
            ),
        ]
        plan = bonus_workers.plan_reinforcement(jobs, max_nodes=20, max_bonus=5)
        self.assertEqual(plan["target_os"], "none")
        self.assertEqual(plan["bonus_count"], 0)

    def test_plan_reinforcement_skips_already_expanded_20_node_lane(self) -> None:
        jobs = [
            _make_job(
                "Linux / node (01/20)",
                "in_progress",
                [("Configure and build with FASTBuild", "in_progress")],
            ),
        ]
        plan = bonus_workers.plan_reinforcement(jobs, max_nodes=20, max_bonus=5)
        self.assertEqual(plan["status"], "already_full")
        self.assertEqual(plan["target_os"], "none")
        self.assertEqual(plan["bonus_count"], 0)

    def test_plan_reinforcement_waits_while_prepare_job_settling(self) -> None:
        jobs = [
            _make_job("Windows / node (01/15)", "completed"),
            _make_job("Linux / Resolve build metadata", "in_progress"),
        ]
        plan = bonus_workers.plan_reinforcement(jobs, max_nodes=20, max_bonus=5)
        self.assertEqual(plan["status"], "settling")
        self.assertEqual(plan["target_os"], "none")

    def test_plan_reinforcement_handles_nested_vtest_lane_names(self) -> None:
        jobs = [
            _make_job(
                "Visual Tests / Reference PNGs / node (01/15)",
                "in_progress",
                [("Prepare workspace and tools", "in_progress")],
            ),
        ]
        plan = bonus_workers.plan_reinforcement(jobs, max_nodes=20, max_bonus=5)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["target_os"], "linux")
        self.assertEqual(plan["target_lane"], "Visual Tests / Reference PNGs")
        self.assertEqual(plan["bonus_count"], 5)

    def test_match_bonus_slot_and_hosts_file_update_is_idempotent(self) -> None:
        self.assertEqual(
            bonus_workers.match_bonus_slot("fbn-lin-123-1-bonus-3", "fbn-lin-123-1-", 5),
            3,
        )
        self.assertEqual(
            bonus_workers.match_bonus_slot("fbn-lin-123-1-bonus-6", "fbn-lin-123-1-", 5),
            0,
        )
        self.assertEqual(
            bonus_workers.match_bonus_slot("fbn-lin-123-1-03", "fbn-lin-123-1-", 5),
            0,
        )

        with tempfile.TemporaryDirectory() as tmp:
            hosts_file = os.path.join(tmp, "hosts")
            with open(hosts_file, "w", encoding="utf-8") as fh:
                fh.write("127.0.0.1 localhost")

            added_first = bonus_workers.update_hosts_entries(
                {"fbn-bonus-1.fbn": "100.64.0.11", "fbn-bonus-2.fbn": "100.64.0.12"},
                hosts_path=hosts_file,
                use_sudo=False,
            )
            self.assertEqual(added_first, 2)

            added_second = bonus_workers.update_hosts_entries(
                {"fbn-bonus-1.fbn": "100.64.0.11"},
                hosts_path=hosts_file,
                use_sudo=False,
            )
            self.assertEqual(added_second, 0)

            with open(hosts_file, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn("100.64.0.11 fbn-bonus-1.fbn\n", content)
            self.assertIn("100.64.0.12 fbn-bonus-2.fbn\n", content)

    def test_probe_primary_status_reads_primary_job_name(self) -> None:
        state = shard_sync.SyncState(expected_shards=0)
        server = shard_sync.start_sync_server(
            port=0,
            build_dir="",
            fbuild_cache_dir="",
            qmlcache_dir="",
            state=state,
            primary_job_name="node (04/15)",
        )
        try:
            port = server.server_address[1]
            status = bonus_workers.probe_primary_status("127.0.0.1", port, timeout_sec=2.0)
            self.assertIsNotNone(status)
            assert status is not None
            self.assertFalse(status["done"])
            self.assertEqual(status["primary_job_name"], "node (04/15)")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
