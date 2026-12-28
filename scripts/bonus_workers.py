#!/usr/bin/env python3
"""Dynamic post-macOS node expansion and mid-build bonus FASTBuild worker coordination."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request


WINDOWS_TOP_LANES = frozenset({"Windows"})
LINUX_TOP_LANES = frozenset({"Linux", "Unit Tests", "Visual Tests"})
IGNORED_TOP_LANES = frozenset({"macOS", "Reinforce"})

# Step names that only execute on Primary after FASTBuild compilation finishes.
POST_BUILD_STEPS = frozenset(
    {
        "Run distributed tests",
        "Generate PortableApps launcher",
        "Upload windows_portable artifact",
        "Upload windows_x64 artifact",
        "Upload linux_x64 AppImage artifact",
        "Upload vtest AppImage artifact",
        "Upload vtest PNG pack artifact",
        "Upload vtest visual diff report",
        "Publish rolling pre-release assets",
        "Publish to rolling pre-release",
        "Prepare caches and write summary",
        "Save FASTBuild cache",
        "Save FASTBuild Release cache",
        "Save FASTBuild Debug cache",
        "Save meta cache",
        "Clean up superseded caches",
    }
)

NODE_JOB_RE = re.compile(r"^node\s*\(\s*\d+\s*/\s*(\d+)\s*\)$")
BONUS_HOST_RE = re.compile(r"bonus-(\d+)$")


def split_job_name(job_name: str) -> tuple[str, str, str]:
    """Return (top_lane, full_lane, leaf_name) for a GitHub Actions job name."""
    parts = [p.strip() for p in (job_name or "").split(" / ") if p.strip()]
    if not parts:
        return "", "", ""
    if len(parts) == 1:
        return parts[0], parts[0], parts[0]
    return parts[0], " / ".join(parts[:-1]), parts[-1]


def lane_os_kind(top_lane: str) -> str:
    """Map a top-level workflow lane name to its runner OS family."""
    if top_lane in WINDOWS_TOP_LANES:
        return "windows"
    if top_lane in LINUX_TOP_LANES:
        return "linux"
    return ""


def is_prepare_leaf(leaf_name: str) -> bool:
    """Return True if a job leaf name corresponds to a metadata/planning job."""
    return "Resolve build metadata" in leaf_name or "Resolve Reference" in leaf_name


def parse_node_total(leaf_name: str) -> int:
    """Extract total node count from 'node (01/15)' leaf names, or 0 if not a node job."""
    match = NODE_JOB_RE.match(leaf_name)
    if not match:
        return 0
    return int(match.group(1))


def has_entered_post_build(jobs: list[dict[str, Any]]) -> bool:
    """Return True if any job in the list has started or completed a non-skipped post-build step."""
    for job in jobs:
        for step in job.get("steps") or []:
            step_name = step.get("name") or ""
            step_status = step.get("status") or ""
            step_conclusion = step.get("conclusion") or ""
            if (
                step_name in POST_BUILD_STEPS
                and step_status in ("in_progress", "completed")
                and step_conclusion != "skipped"
            ):
                return True
    return False


def is_lane_build_finished(jobs: list[dict[str, Any]], target_lane: str) -> bool:
    """Return True if all node jobs in target_lane finished or Primary entered post-build."""
    lane_nodes: list[dict[str, Any]] = []
    for job in jobs:
        _, full_lane, leaf = split_job_name(job.get("name") or "")
        if full_lane == target_lane and parse_node_total(leaf) > 0:
            lane_nodes.append(job)

    if not lane_nodes:
        return False

    if has_entered_post_build(lane_nodes):
        return True

    return all((job.get("status") or "") == "completed" for job in lane_nodes)


def should_expand_nodes(
    jobs: list[dict[str, Any]],
    wait_lane: str,
    requested_nodes: int,
    expand_nodes: int,
) -> int:
    """Return expand_nodes when all jobs in wait_lane have completed, else requested_nodes."""
    if expand_nodes <= requested_nodes:
        return requested_nodes

    wait_jobs: list[dict[str, Any]] = []
    for job in jobs:
        top_lane, _, _ = split_job_name(job.get("name") or "")
        if top_lane == wait_lane:
            wait_jobs.append(job)

    if not wait_jobs:
        return requested_nodes

    if all((job.get("status") or "") == "completed" for job in wait_jobs):
        return expand_nodes
    return requested_nodes


def plan_reinforcement(
    jobs: list[dict[str, Any]],
    max_nodes: int = 20,
    max_bonus: int = 5,
) -> dict[str, Any]:
    """Decide whether to spawn bonus workers for an active Windows or Linux lane."""
    # Wait if a Windows/Linux prepare job is still running so we do not race auto-expansion.
    for job in jobs:
        top_lane, _, leaf = split_job_name(job.get("name") or "")
        if top_lane in IGNORED_TOP_LANES or not lane_os_kind(top_lane):
            continue
        status = job.get("status") or ""
        if is_prepare_leaf(leaf) and status in ("queued", "in_progress"):
            return {
                "status": "settling",
                "target_os": "none",
                "target_lane": "",
                "bonus_count": 0,
                "lane_nodes": 0,
            }

    lanes: dict[str, dict[str, Any]] = {}
    for job in jobs:
        top_lane, full_lane, leaf = split_job_name(job.get("name") or "")
        os_kind = lane_os_kind(top_lane)
        if not os_kind:
            continue
        node_total = parse_node_total(leaf)
        if node_total <= 0:
            continue
        entry = lanes.setdefault(
            full_lane,
            {"os": os_kind, "declared_nodes": node_total, "jobs": []},
        )
        entry["declared_nodes"] = max(entry["declared_nodes"], node_total)
        entry["jobs"].append(job)

    for full_lane, info in lanes.items():
        lane_jobs = info["jobs"]
        has_active = any(
            (job.get("status") or "") in ("queued", "in_progress")
            for job in lane_jobs
        )
        if not has_active:
            continue
        if has_entered_post_build(lane_jobs):
            continue

        lane_nodes = max(info["declared_nodes"], len(lane_jobs))
        if lane_nodes >= max_nodes:
            return {
                "status": "already_full",
                "target_os": "none",
                "target_lane": full_lane,
                "bonus_count": 0,
                "lane_nodes": lane_nodes,
            }

        bonus_count = min(max_bonus, max_nodes - lane_nodes)
        if bonus_count <= 0:
            continue
        return {
            "status": "ready",
            "target_os": info["os"],
            "target_lane": full_lane,
            "bonus_count": bonus_count,
            "lane_nodes": lane_nodes,
        }

    return {
        "status": "idle",
        "target_os": "none",
        "target_lane": "",
        "bonus_count": 0,
        "lane_nodes": 0,
    }


def fetch_run_jobs(repo: str, run_id: str, token: str) -> list[dict[str, Any]]:
    """Fetch all jobs for a GitHub Actions workflow run."""
    if not repo or not run_id or not token:
        return []
    jobs: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        url = (
            f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs"
            f"?per_page=100&page={page}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "musescore-fast-build",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        batch = payload.get("jobs") or []
        jobs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return jobs


def resolve_tailscale_cli() -> str:
    """Find the tailscale CLI path on Linux or Windows."""
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        "/usr/bin/tailscale",
        "/usr/local/bin/tailscale",
    ):
        if os.path.exists(candidate):
            return candidate
    return ""


def read_tailscale_peers(ts_cli: str) -> list[tuple[str, str]]:
    """Return [(hostname_lower, ipv4)] for all online Tailscale peers."""
    if not ts_cli:
        return []
    try:
        raw = subprocess.check_output([ts_cli, "status", "--json"], text=True, timeout=10)
        status = json.loads(raw)
    except Exception:
        return []

    peers = status.get("Peer") or {}
    out: list[tuple[str, str]] = []
    for peer in peers.values():
        if not peer.get("Online"):
            continue
        host = (peer.get("HostName") or "").strip().lower()
        ipv4 = ""
        for ip in peer.get("TailscaleIPs") or []:
            if "." in ip:
                ipv4 = ip
                break
        if host and ipv4:
            out.append((host, ipv4))
    return out


def probe_tcp(ip: str, port: int, timeout_sec: float = 1.0) -> bool:
    """Return True if a TCP connection to (ip, port) succeeds."""
    try:
        with socket.create_connection((ip, port), timeout=timeout_sec):
            return True
    except OSError:
        return False


def probe_primary_status(ip: str, port: int, timeout_sec: float = 1.5) -> dict[str, Any] | None:
    """Query GET /status on a candidate Primary node; return JSON payload or None."""
    url = f"http://{ip}:{port}/status"
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok") is True:
                return data
    except Exception:
        return None
    return None


def default_hosts_path() -> str:
    """Return the platform system hosts file path."""
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        return os.path.join(system_root, "System32", "drivers", "etc", "hosts")
    return "/etc/hosts"


def update_hosts_entries(
    entries: dict[str, str],
    hosts_path: str = "",
    use_sudo: bool = False,
) -> int:
    """Append missing alias -> ip mappings to the hosts file; return count added."""
    if not entries:
        return 0
    path = hosts_path or default_hosts_path()
    existing_lines: list[str] = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                existing_lines = fh.readlines()
        except OSError:
            existing_lines = []

    existing_pairs: set[tuple[str, str]] = set()
    for line in existing_lines:
        stripped = line.split("#", 1)[0].strip()
        tokens = stripped.split()
        if len(tokens) >= 2:
            ip = tokens[0]
            for alias in tokens[1:]:
                existing_pairs.add((alias.lower(), ip))

    to_add: list[str] = []
    for alias, ip in sorted(entries.items()):
        if (alias.lower(), ip) in existing_pairs:
            continue
        to_add.append(f"{ip} {alias}\n")

    if not to_add:
        return 0

    payload = "".join(to_add)
    if use_sudo and os.name != "nt":
        subprocess.run(
            ["sudo", "tee", "-a", path],
            input=payload,
            text=True,
            stdout=subprocess.DEVNULL,
            check=True,
        )
    else:
        needs_leading_newline = bool(existing_lines) and not existing_lines[-1].endswith("\n")
        with open(path, "a", encoding="utf-8") as fh:
            if needs_leading_newline:
                fh.write("\n")
            fh.write(payload)

    if os.name == "nt" and not hosts_path:
        subprocess.run(
            ["ipconfig", "/flushdns"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    return len(to_add)


def match_bonus_slot(hostname: str, node_prefix: str, max_slots: int) -> int:
    """Return 1-based bonus slot index if hostname matches '<node_prefix>bonus-<k>', else 0."""
    host_lower = hostname.strip().lower()
    prefix_lower = f"{node_prefix.strip().lower()}bonus-"
    if not host_lower.startswith(prefix_lower):
        return 0
    suffix = host_lower[len(prefix_lower) :]
    if not suffix.isdigit():
        return 0
    slot = int(suffix)
    if slot < 1 or slot > max_slots:
        return 0
    return slot


def watch_bonus_workers(
    node_prefix: str,
    max_slots: int,
    fbuild_port: int = 31264,
    interval_sec: float = 3.0,
    timeout_sec: float = 3600.0,
    hosts_path: str = "",
    stop_file: str = "",
) -> int:
    """Watch Tailscale for bonus workers and register reachable peers in the hosts file."""
    if max_slots <= 0:
        return 0
    ts_cli = resolve_tailscale_cli()
    if not ts_cli:
        print("bonus_workers: tailscale CLI not found; watcher exiting.", flush=True)
        return 0

    use_sudo = os.name != "nt" and not hosts_path
    registered: dict[int, str] = {}
    deadline = time.monotonic() + timeout_sec

    while len(registered) < max_slots and time.monotonic() < deadline:
        if stop_file and os.path.exists(stop_file):
            break
        peers = read_tailscale_peers(ts_cli)
        new_entries: dict[str, str] = {}
        for host, ipv4 in peers:
            slot = match_bonus_slot(host, node_prefix, max_slots)
            if slot <= 0 or slot in registered:
                continue
            if not probe_tcp(ipv4, fbuild_port, timeout_sec=1.0):
                continue
            alias = f"fbn-bonus-{slot}.fbn"
            new_entries[alias] = ipv4
            registered[slot] = ipv4
            print(
                f"Bonus worker ready: {host} ({ipv4}:{fbuild_port}) -> {alias}",
                flush=True,
            )

        if new_entries:
            try:
                update_hosts_entries(new_entries, hosts_path=hosts_path, use_sudo=use_sudo)
            except Exception as exc:
                print(f"::warning::Failed updating hosts for bonus workers: {exc}", flush=True)

        if len(registered) >= max_slots:
            break
        if stop_file and os.path.exists(stop_file):
            break
        time.sleep(interval_sec)

    return 0


def wait_for_active_primary(
    node_prefix: str,
    control_port: int,
    target_lane: str,
    repo: str,
    run_id: str,
    token: str,
    discover_timeout_sec: float = 300.0,
    wait_timeout_sec: float = 3600.0,
) -> int:
    """Discover the active Primary over Tailscale and wait until it marks the build done."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import shard_sync  # noqa: PLC0415

    ts_cli = resolve_tailscale_cli()
    if not ts_cli:
        print("::warning::tailscale CLI not found; bonus worker exiting.", flush=True)
        return 0

    prefix_lower = node_prefix.strip().lower()
    deadline = time.monotonic() + discover_timeout_sec
    last_api_check = 0.0

    while time.monotonic() < deadline:
        peers = read_tailscale_peers(ts_cli)
        candidates = [
            (host, ip)
            for host, ip in peers
            if host.startswith(prefix_lower) and "bonus-" not in host
        ]

        if candidates:
            with ThreadPoolExecutor(max_workers=min(16, len(candidates))) as pool:
                futures = [
                    (host, ip, pool.submit(probe_primary_status, ip, control_port, 1.5))
                    for host, ip in candidates
                ]
                for host, ip, fut in futures:
                    status = fut.result()
                    if status is None:
                        continue
                    primary_job = str(status.get("primary_job_name") or "")
                    if status.get("done") is True:
                        print(
                            f"Primary {host} ({ip}:{control_port}) already done; bonus worker exiting.",
                            flush=True,
                        )
                        return 0
                    job_label = f", job '{primary_job}'" if primary_job else ""
                    print(
                        f"Discovered Primary {host} ({ip}:{control_port}{job_label}); "
                        "serving FASTBuild jobs until Primary completes...",
                        flush=True,
                    )
                    reason = shard_sync.wait_for_primary_done(
                        primary_ip=ip,
                        port=control_port,
                        build_job_name="",
                        build_step_name="Configure and build with FASTBuild",
                        timeout_sec=wait_timeout_sec,
                    )
                    print(f"Primary build finished ({reason}); bonus worker exiting.", flush=True)
                    return 0

        now = time.monotonic()
        if target_lane and (now - last_api_check) >= 15.0:
            last_api_check = now
            try:
                jobs = fetch_run_jobs(repo, run_id, token)
            except Exception:
                jobs = []
            if jobs and is_lane_build_finished(jobs, target_lane):
                print(
                    f"Target lane '{target_lane}' already left build phase; bonus worker exiting.",
                    flush=True,
                )
                return 0

        time.sleep(2.0)

    print(
        f"Timed out after {discover_timeout_sec:.0f}s waiting for Primary control server; exiting.",
        flush=True,
    )
    return 0


def write_github_outputs(outputs: dict[str, str]) -> None:
    """Append key=value pairs to GITHUB_OUTPUT when present, otherwise print them."""
    gh_out = os.environ.get("GITHUB_OUTPUT") or ""
    lines = [f"{k}={v}\n" for k, v in outputs.items()]
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.writelines(lines)
    for line in lines:
        print(line.rstrip("\n"), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Post-macOS node expansion and bonus worker helper")
    parser.add_argument(
        "--mode",
        required=True,
        choices=["check-expand", "plan", "watch", "wait-primary"],
    )
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--wait-lane", default="macOS")
    parser.add_argument("--requested-nodes", type=int, default=15)
    parser.add_argument("--expand-nodes", type=int, default=20)
    parser.add_argument("--max-nodes", type=int, default=20)
    parser.add_argument("--max-bonus", type=int, default=5)
    parser.add_argument("--settle-seconds", type=float, default=25.0)
    parser.add_argument("--node-prefix", default="")
    parser.add_argument("--max-slots", type=int, default=5)
    parser.add_argument("--fbuild-port", type=int, default=31264)
    parser.add_argument("--control-port", type=int, default=31265)
    parser.add_argument("--target-lane", default="")
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--discover-timeout", type=float, default=300.0)
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--hosts-file", default="")
    parser.add_argument("--stop-file", default="")
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""

    if args.mode == "check-expand":
        if args.expand_nodes <= args.requested_nodes:
            print(args.requested_nodes)
            return 0
        try:
            jobs = fetch_run_jobs(args.repo, args.run_id, token)
        except Exception as exc:
            print(f"::warning::check-expand API query failed: {exc}", file=sys.stderr)
            print(args.requested_nodes)
            return 0
        resolved = should_expand_nodes(
            jobs=jobs,
            wait_lane=args.wait_lane,
            requested_nodes=args.requested_nodes,
            expand_nodes=args.expand_nodes,
        )
        print(resolved)
        return 0

    if args.mode == "plan":
        deadline = time.monotonic() + max(0.0, args.settle_seconds)
        plan: dict[str, Any] = {
            "status": "idle",
            "target_os": "none",
            "target_lane": "",
            "bonus_count": 0,
            "lane_nodes": 0,
        }
        while True:
            try:
                jobs = fetch_run_jobs(args.repo, args.run_id, token)
            except Exception as exc:
                print(f"::warning::reinforcement plan API query failed: {exc}", file=sys.stderr)
                break
            plan = plan_reinforcement(
                jobs=jobs,
                max_nodes=args.max_nodes,
                max_bonus=args.max_bonus,
            )
            if plan["status"] != "settling" or time.monotonic() >= deadline:
                break
            print("Waiting for active prepare job to finalize node matrix...", flush=True)
            time.sleep(3.0)

        if plan["status"] != "ready":
            plan["target_os"] = "none"
            plan["bonus_count"] = 0

        matrix = [str(i) for i in range(1, int(plan["bonus_count"]) + 1)]
        write_github_outputs(
            {
                "target_os": str(plan["target_os"]),
                "target_lane": str(plan["target_lane"]),
                "bonus_count": str(plan["bonus_count"]),
                "node_matrix": json.dumps(matrix, separators=(",", ":")),
            }
        )
        print(
            f"Reinforcement plan: status={plan['status']}, target_os={plan['target_os']}, "
            f"target_lane='{plan['target_lane']}', lane_nodes={plan['lane_nodes']}, "
            f"bonus_count={plan['bonus_count']}",
            flush=True,
        )
        return 0

    if args.mode == "watch":
        return watch_bonus_workers(
            node_prefix=args.node_prefix,
            max_slots=args.max_slots,
            fbuild_port=args.fbuild_port,
            interval_sec=args.interval,
            timeout_sec=args.timeout,
            hosts_path=args.hosts_file,
            stop_file=args.stop_file,
        )

    if args.mode == "wait-primary":
        return wait_for_active_primary(
            node_prefix=args.node_prefix,
            control_port=args.control_port,
            target_lane=args.target_lane,
            repo=args.repo,
            run_id=args.run_id,
            token=token,
            discover_timeout_sec=args.discover_timeout,
            wait_timeout_sec=args.timeout,
        )

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
