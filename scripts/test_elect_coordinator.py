#!/usr/bin/env python3
"""Unit tests for scripts/elect_coordinator.py."""

from __future__ import annotations

import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import elect_coordinator  # noqa: E402


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestElectCoordinator(unittest.TestCase):
    def test_select_leader_highest_score_and_tie_break(self) -> None:
        entries = [
            {"node": 3, "ip": "100.0.0.3", "score": 12.5, "cpu": "A"},
            {"node": 1, "ip": "100.0.0.1", "score": 18.0, "cpu": "B"},
            {"node": 2, "ip": "100.0.0.2", "score": 18.0, "cpu": "C"},
        ]
        winner = elect_coordinator.select_leader(entries)
        self.assertEqual(winner["node"], 1)

        entries.append({"node": 5, "ip": "100.0.0.5", "score": 21.4, "cpu": "D"})
        winner2 = elect_coordinator.select_leader(entries)
        self.assertEqual(winner2["node"], 5)

    def test_parse_node_index(self) -> None:
        self.assertEqual(elect_coordinator.parse_node_index("fbn-123-1-01", "fbn-123-1-"), 1)
        self.assertEqual(elect_coordinator.parse_node_index("fbn-123-1-7", "fbn-123-1-"), 7)
        self.assertEqual(elect_coordinator.parse_node_index("FBN-123-1-20", "fbn-123-1-"), 20)
        self.assertIsNone(elect_coordinator.parse_node_index("fbn-123-1-0", "fbn-123-1-"))
        self.assertIsNone(elect_coordinator.parse_node_index("fbn-123-1-abc", "fbn-123-1-"))
        self.assertIsNone(elect_coordinator.parse_node_index("other-1", "fbn-123-1-"))

    def test_format_node_job_name_zero_pads_two_digit_clusters(self) -> None:
        self.assertEqual(elect_coordinator.format_node_job_name(1, 20), "node (01/20)")
        self.assertEqual(elect_coordinator.format_node_job_name(20, 20), "node (20/20)")
        self.assertEqual(elect_coordinator.format_node_job_name(3, 10), "node (03/10)")
        self.assertEqual(elect_coordinator.format_node_job_name(3, 8), "node (3/8)")
        self.assertEqual(elect_coordinator.format_node_job_name(1, 1), "node (1/1)")

    def test_cpu_benchmark_returns_positive_score(self) -> None:
        score = elect_coordinator.run_cpu_benchmark(duration_sec=0.2, workers=2)
        self.assertGreater(score, 0.0)

    def test_election_http_server_score_and_decision_acks(self) -> None:
        port = _free_tcp_port()
        self_entry = {"node": 1, "ip": "127.0.0.1", "score": 15.25, "cpu": "TestCPU"}
        state = elect_coordinator.ElectionState(self_entry)
        server = elect_coordinator.start_election_server(port, state)
        try:
            got_score = elect_coordinator.http_get_json("127.0.0.1", port, "/score")
            self.assertEqual(got_score, self_entry)

            pending = elect_coordinator.http_get_json("127.0.0.1", port, "/decision?from=2")
            self.assertEqual(pending, {"status": "pending"})
            self.assertEqual(state.acked_count(), 0)

            decision = {
                "status": "decided",
                "leader_node": 2,
                "leader_ip": "100.0.0.2",
                "leader_score": 22.5,
                "leader_cpu": "FastCPU",
                "participants": [self_entry],
            }
            state.set_decision(decision)

            decided2 = elect_coordinator.http_get_json("127.0.0.1", port, "/decision?from=2")
            self.assertEqual(decided2["status"], "decided")
            self.assertEqual(decided2["leader_node"], 2)
            self.assertEqual(state.acked_count(), 1)

            # Duplicate ack from node 2 must not double-count.
            elect_coordinator.http_get_json("127.0.0.1", port, "/decision?from=2")
            self.assertEqual(state.acked_count(), 1)

            elect_coordinator.http_get_json("127.0.0.1", port, "/decision?from=3")
            self.assertEqual(state.acked_count(), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_assign_cluster_roles_fastest_and_mid_strategies(self) -> None:
        entries = [
            {"node": 1, "ip": "100.0.0.1", "score": 18.2, "cpu": "Zen5"},
            {"node": 2, "ip": "100.0.0.2", "score": 13.0, "cpu": "Zen4-A"},
            {"node": 3, "ip": "100.0.0.3", "score": 12.8, "cpu": "Zen4-B"},
            {"node": 4, "ip": "100.0.0.4", "score": 10.1, "cpu": "Xeon-A"},
            {"node": 5, "ip": "100.0.0.5", "score": 9.8, "cpu": "Xeon-B"},
            {"node": 6, "ip": "100.0.0.6", "score": 9.5, "cpu": "Xeon-C"},
            {"node": 7, "ip": "100.0.0.7", "score": 9.0, "cpu": "EPYC-A"},
            {"node": 8, "ip": "100.0.0.8", "score": 8.5, "cpu": "EPYC-B"},
            {"node": 9, "ip": "100.0.0.9", "score": 4.0, "cpu": "Throttled"},
        ]

        fastest = elect_coordinator.assign_cluster_roles(entries, coordinator_count=3, strategy="fastest")
        self.assertEqual(fastest["strategy"], "fastest")
        self.assertEqual([c["node"] for c in fastest["coordinators"]], [1, 2, 3])
        all_workers_fastest = [w for c in fastest["coordinators"] for w in c["worker_nodes"]]
        self.assertEqual(len(all_workers_fastest), 6)
        self.assertEqual(len(set(all_workers_fastest)), 6)
        self.assertTrue(set(all_workers_fastest).isdisjoint({1, 2, 3}))

        # In mid strategy, top 3 fastest nodes (1, 2, 3) go to Workers and ranks 4..6 become Coordinators.
        mid = elect_coordinator.assign_cluster_roles(entries, coordinator_count=3, strategy="mid")
        self.assertEqual(mid["strategy"], "mid")
        self.assertEqual([c["node"] for c in mid["coordinators"]], [4, 5, 6])
        all_workers_mid = [w for c in mid["coordinators"] for w in c["worker_nodes"]]
        self.assertEqual(set(all_workers_mid), {1, 2, 3, 7, 8, 9})

        decision = {
            "status": "decided",
            "strategy": "fastest",
            "coordinator_count": 3,
            "leader_node": 1,
            "leader_ip": "100.0.0.1",
            "leader_score": 18.2,
            "leader_cpu": "Zen5",
            "coordinators": fastest["coordinators"],
            "worker_to_shard": fastest["worker_to_shard"],
            "participants": entries,
        }
        p_out = elect_coordinator.resolve_node_outputs(decision, 1, 20, "fbn-99-1-", 18.2)
        self.assertEqual(p_out["role"], "coordinator")
        self.assertEqual(p_out["is_primary"], "true")
        self.assertEqual(p_out["shard_index"], "1")
        self.assertEqual(p_out["shard_count"], "3")
        # Median of [18.2, 13.0, 12.8] is 13.0 -> 18.2 clamps to +15% (14.95).
        self.assertEqual(p_out["shard_weights"], "14.95,13.00,12.80")
        self.assertEqual(p_out["secondary_job_names"], "node (02/20),node (03/20)")

        s2_out = elect_coordinator.resolve_node_outputs(decision, 2, 20, "fbn-99-1-", 13.0)
        self.assertEqual(s2_out["role"], "coordinator")
        self.assertEqual(s2_out["is_primary"], "false")
        self.assertEqual(s2_out["shard_index"], "2")

        w_node = fastest["coordinators"][1]["worker_nodes"][0]
        w_out = elect_coordinator.resolve_node_outputs(decision, w_node, 20, "fbn-99-1-", 9.5)
        self.assertEqual(w_out["role"], "worker")
        self.assertEqual(w_out["assigned_coord_job_name"], "node (02/20)")

    def test_election_http_server_push_decision_wakes_participant(self) -> None:
        state = elect_coordinator.ElectionState({"node": 5, "ip": "127.0.0.1", "score": 14.0, "cpu": "TestCPU"})
        server = elect_coordinator.start_election_server(0, state)
        try:
            port = server.server_address[1]
            self.assertFalse(state.decision_event.is_set())
            payload = {"status": "decided", "leader_node": 5, "coordinator_count": 4}
            ok = elect_coordinator.http_post_json("127.0.0.1", port, "/decision", payload, timeout=1.0)
            self.assertTrue(ok)
            self.assertTrue(state.decision_event.is_set())
            self.assertEqual(state.get_decision().get("leader_node"), 5)
        finally:
            server.shutdown()
            server.server_close()

    def test_assign_cluster_roles_assigns_unreported_late_nodes_as_workers(self) -> None:
        entries = [
            {"node": 1, "ip": "100.0.0.1", "score": 280.0, "cpu": "EPYC"},
            {"node": 2, "ip": "100.0.0.2", "score": 270.0, "cpu": "EPYC"},
            {"node": 3, "ip": "100.0.0.3", "score": 260.0, "cpu": "EPYC"},
            {"node": 4, "ip": "100.0.0.4", "score": 250.0, "cpu": "EPYC"},
            {"node": 5, "ip": "100.0.0.5", "score": 240.0, "cpu": "EPYC"},
        ]
        res = elect_coordinator.assign_cluster_roles(entries, coordinator_count=3, total_nodes=8)
        self.assertEqual([c["node"] for c in res["coordinators"]], [1, 2, 3])
        all_workers = [w for c in res["coordinators"] for w in c["worker_nodes"]]
        self.assertEqual(set(all_workers), {4, 5, 6, 7, 8})
        for late in (6, 7, 8):
            self.assertIn(str(late), res["worker_to_shard"])

    def test_api_fallback_decision_sets_watch_all_coordinators_sentinel(self) -> None:
        api_dec = {
            "status": "decided",
            "strategy": "fastest",
            "coordinator_count": 1,
            "leader_node": 1,
            "leader_ip": "",
            "leader_score": 0.0,
            "leader_cpu": "unknown",
            "watch_all_coordinators": True,
            "coordinators": [
                {
                    "shard_index": 1,
                    "node": 1,
                    "ip": "",
                    "score": 0.0,
                    "cpu": "unknown",
                    "worker_nodes": [],
                    "worker_speed_sum": 0.0,
                }
            ],
            "worker_to_shard": {},
            "participants": [],
        }
        out = elect_coordinator.resolve_node_outputs(api_dec, 19, 20, "fbn-99-1-", 200.0)
        self.assertEqual(out["role"], "worker")
        self.assertEqual(out["primary_job_name"], "__ALL_COORDINATORS__")

    def test_zone_cloud_parsing(self) -> None:
        self.assertEqual(elect_coordinator._zone_cloud("aws:us-east-1"), "aws")
        self.assertEqual(elect_coordinator._zone_cloud("azure:ord"), "azure")
        self.assertEqual(elect_coordinator._zone_cloud("derp:iad"), "derp")
        self.assertEqual(elect_coordinator._zone_cloud("unknown"), "unknown")
        self.assertEqual(elect_coordinator._zone_cloud(""), "unknown")

    def test_assign_cluster_roles_keeps_all_coordinators_in_same_zone_or_cloud(self) -> None:
        # Minority AWS nodes are faster, but Azure has enough nodes for all K=3 coordinators.
        entries = [
            {"node": 1, "ip": "100.0.0.1", "score": 320.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 2, "ip": "100.0.0.2", "score": 310.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 3, "ip": "100.0.0.3", "score": 250.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 4, "ip": "100.0.0.4", "score": 245.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 5, "ip": "100.0.0.5", "score": 240.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 6, "ip": "100.0.0.6", "score": 235.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 7, "ip": "100.0.0.7", "score": 230.0, "cpu": "EPYC", "zone": "azure:ord"},
        ]
        res = elect_coordinator.assign_cluster_roles(entries, coordinator_count=3)
        self.assertEqual(res["coordinator_zone"], "azure:ord")
        self.assertEqual([c["node"] for c in res["coordinators"]], [3, 4, 5])
        all_workers = {w for c in res["coordinators"] for w in c["worker_nodes"]}
        self.assertEqual(all_workers, {1, 2, 6, 7})

        # No single zone has K=3, so election falls back to a cloud with >= K nodes (azure).
        split_regions = [
            {"node": 1, "ip": "100.0.0.1", "score": 330.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 2, "ip": "100.0.0.2", "score": 320.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 3, "ip": "100.0.0.3", "score": 260.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 4, "ip": "100.0.0.4", "score": 255.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 5, "ip": "100.0.0.5", "score": 250.0, "cpu": "EPYC", "zone": "azure:iad"},
            {"node": 6, "ip": "100.0.0.6", "score": 245.0, "cpu": "EPYC", "zone": "azure:iad"},
        ]
        res_cloud = elect_coordinator.assign_cluster_roles(split_regions, coordinator_count=3)
        self.assertEqual(res_cloud["coordinator_zone"], "azure")
        self.assertEqual([c["node"] for c in res_cloud["coordinators"]], [3, 4, 5])

        # When multiple zones each have >= K nodes, choose the zone with the highest top-K score sum.
        two_full_zones = [
            {"node": 1, "ip": "100.0.0.1", "score": 300.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 2, "ip": "100.0.0.2", "score": 295.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 3, "ip": "100.0.0.3", "score": 290.0, "cpu": "EPYC", "zone": "aws:us-east-1"},
            {"node": 4, "ip": "100.0.0.4", "score": 260.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 5, "ip": "100.0.0.5", "score": 255.0, "cpu": "EPYC", "zone": "azure:ord"},
            {"node": 6, "ip": "100.0.0.6", "score": 250.0, "cpu": "EPYC", "zone": "azure:ord"},
        ]
        res_fast_zone = elect_coordinator.assign_cluster_roles(two_full_zones, coordinator_count=3)
        self.assertEqual(res_fast_zone["coordinator_zone"], "aws:us-east-1")
        self.assertEqual([c["node"] for c in res_fast_zone["coordinators"]], [1, 2, 3])

    def test_secondary_overflow_includes_primary_ip(self) -> None:
        entries = [
            {"node": 1, "ip": "100.0.0.1", "score": 300.0, "cpu": "M", "zone": "macos"},
            {"node": 2, "ip": "100.0.0.2", "score": 290.0, "cpu": "M", "zone": "macos"},
            {"node": 3, "ip": "100.0.0.3", "score": 280.0, "cpu": "M", "zone": "macos"},
        ]
        decision = elect_coordinator.assign_cluster_roles(entries, coordinator_count=3)
        primary_out = elect_coordinator.resolve_node_outputs(
            decision, node_idx=1, total_nodes=3, prefix="fbn-", self_score=300.0
        )
        sec2_out = elect_coordinator.resolve_node_outputs(
            decision, node_idx=2, total_nodes=3, prefix="fbn-", self_score=290.0
        )
        self.assertEqual(primary_out["other_secondary_ips"], "100.0.0.2,100.0.0.3")
        self.assertEqual(sec2_out["other_secondary_ips"], "100.0.0.1,100.0.0.3")

    def test_detect_leader_via_github_api_scopes_to_current_caller(self) -> None:
        import json
        from unittest import mock

        payload = {
            "jobs": [
                {
                    "id": 100,
                    "name": "Windows / node (02/20)",
                    "status": "completed",
                    "conclusion": "success",
                    "runner_name": "GitHub Actions 102",
                    "steps": [{"name": "Restore Qt cache", "status": "completed", "conclusion": "success"}],
                },
                {
                    "id": 200,
                    "name": "Linux / node (07/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 207",
                    "steps": [{"name": "Restore Qt cache", "status": "in_progress", "conclusion": None}],
                },
                {
                    "id": 201,
                    "name": "Linux / node (19/20)",
                    "status": "in_progress",
                    "conclusion": None,
                    "runner_name": "GitHub Actions 219",
                    "steps": [],
                },
            ]
        }
        env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_NAME": "GitHub Actions 219",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("elect_coordinator.subprocess.check_output", return_value=json.dumps(payload)),
        ):
            decision = elect_coordinator.detect_leader_via_github_api(20)
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertEqual(decision["leader_node"], 7)


if __name__ == "__main__":
    unittest.main()

