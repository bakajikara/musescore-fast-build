#!/usr/bin/env python3
"""Manage a rolling GitHub pre-release (e.g., nightly) with per-target manifest tracking."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from typing import Any


MANIFEST_PATTERN = re.compile(
    r"<!--\s*nightly-manifest:\s*(\{.*?\})\s*-->",
    re.DOTALL,
)


def parse_manifest(body: str) -> dict[str, dict[str, str]]:
    """Extract the target manifest dict from a GitHub release body."""
    match = MANIFEST_PATTERN.search(body or "")
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    targets = data.get("targets")
    if not isinstance(targets, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for key, val in targets.items():
        if isinstance(key, str) and isinstance(val, dict):
            cleaned[key] = {str(k): str(v) for k, v in val.items()}
    return cleaned


def default_release_title(tag: str) -> str:
    """Return the default GitHub release title for a rolling or branch release tag."""
    clean = (tag or "").strip()
    if not clean or clean == "nightly":
        return "MuseScore Studio Nightly (main)"
    return f"MuseScore Studio ({clean})"


def render_release_body(
    manifest: dict[str, dict[str, str]],
    source_repo: str = "musescore/MuseScore",
    source_ref: str = "main",
    tag: str = "nightly",
    release_repo: str = "",
) -> str:
    """Render a clean Markdown summary table plus embedded JSON manifest comment."""
    clean_tag = (tag or "").strip() or "nightly"
    clean_release_repo = (release_repo or "").strip()
    if clean_tag == "nightly":
        header = f"Automated daily builds of `{source_repo}@{source_ref}`."
    else:
        header = f"Builds of `{source_repo}@{source_ref}` (`{clean_tag}`)."
    lines = [
        header,
        "",
        "| Target | Asset | Commit | Build | Updated (UTC) |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    encoded_tag = urllib.parse.quote(clean_tag, safe="")
    for target in sorted(manifest.keys()):
        entry = manifest[target]
        asset = entry.get("asset", "")
        if asset and clean_release_repo:
            encoded_asset = urllib.parse.quote(asset, safe="")
            asset_url = f"https://github.com/{clean_release_repo}/releases/download/{encoded_tag}/{encoded_asset}"
            asset_cell = f"[`{asset}`]({asset_url})"
        elif asset:
            asset_cell = f"`{asset}`"
        else:
            asset_cell = "-"
        sha = entry.get("sha", "")
        short_sha = sha[:12] if sha else ""
        commit_cell = f"[`{short_sha}`](https://github.com/{source_repo}/commit/{sha})" if sha else "-"
        build_num = entry.get("build_number", "-")
        updated = entry.get("updated_at", "-")
        lines.append(f"| `{target}` | {asset_cell} | {commit_cell} | `{build_num}` | `{updated}` |")

    payload = json.dumps({"targets": manifest}, sort_keys=True, separators=(",", ":"))
    lines.append("")
    lines.append(f"<!-- nightly-manifest: {payload} -->")
    return "\n".join(lines) + "\n"


def check_targets_match_sha(
    manifest: dict[str, dict[str, str]],
    required_targets: list[str],
    expected_sha: str,
) -> tuple[bool, list[str]]:
    """Return (all_match, missing_or_stale_targets) for expected_sha."""
    missing: list[str] = []
    expected_norm = expected_sha.strip().lower()
    for target in required_targets:
        entry = manifest.get(target)
        if not entry:
            missing.append(target)
            continue
        recorded_sha = entry.get("sha", "").strip().lower()
        if not recorded_sha or not (
            recorded_sha.startswith(expected_norm) or expected_norm.startswith(recorded_sha)
        ):
            missing.append(target)
    return len(missing) == 0, missing


def _run_gh(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def fetch_release_body(repo: str, tag: str) -> str | None:
    """Fetch an existing GitHub release body, or return None if the release does not exist."""
    res = _run_gh(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "body", "--jq", ".body"],
        check=False,
    )
    if res.returncode != 0:
        return None
    return res.stdout


RELEASE_EMPTY_BRANCH = "release-empty"


def branch_exists(repo: str, branch: str) -> bool:
    """Return True when the given branch ref exists in the GitHub repository."""
    res = _run_gh(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"],
        check=False,
    )
    return res.returncode == 0


def ensure_release_exists(repo: str, tag: str, title: str, initial_body: str) -> None:
    """Create the rolling pre-release if it does not already exist."""
    existing = fetch_release_body(repo, tag)
    if existing is not None:
        return
    create_cmd = [
        "gh",
        "release",
        "create",
        tag,
        "--repo",
        repo,
        "--title",
        title,
    ]
    # Point release tags at an empty-tree orphan branch when available so auto-generated source archives stay empty.
    if branch_exists(repo, RELEASE_EMPTY_BRANCH):
        create_cmd.extend(["--target", RELEASE_EMPTY_BRANCH])
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
        tmp.write(initial_body)
        notes_path = tmp.name
    try:
        create_cmd.extend(["--notes-file", notes_path, "--prerelease"])
        res = _run_gh(create_cmd, check=False)
        if res.returncode != 0:
            # Handle race condition if another job created the tag concurrently.
            if fetch_release_body(repo, tag) is None:
                raise RuntimeError(f"gh release create failed: {res.stderr.strip()}")
    finally:
        if os.path.exists(notes_path):
            os.remove(notes_path)


def parse_asset_specs(specs: list[str]) -> list[tuple[str, str]]:
    """Parse 'target=path' CLI asset arguments."""
    parsed: list[tuple[str, str]] = []
    for raw in specs:
        if "=" not in raw:
            raise ValueError(f"Invalid --asset spec (expected target=path): {raw}")
        target, path = raw.split("=", 1)
        target = target.strip()
        path = path.strip()
        if not target or not path:
            raise ValueError(f"Invalid --asset spec (empty target or path): {raw}")
        parsed.append((target, path))
    return parsed


def cmd_check(args: argparse.Namespace) -> int:
    """Check whether all requested targets in the rolling release match the expected commit SHA."""
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if not targets:
        print("No targets specified to check.", flush=True)
        return 1
    body = fetch_release_body(args.repo, args.tag)
    if body is None:
        print(f"Rolling release '{args.tag}' does not exist yet.", flush=True)
        return 1
    manifest = parse_manifest(body)
    ok, missing = check_targets_match_sha(manifest, targets, args.sha)
    if ok:
        print(f"Rolling release '{args.tag}' already matches {args.sha[:12]} for {', '.join(targets)}.", flush=True)
        return 0
    print(
        f"Rolling release '{args.tag}' needs update for {', '.join(missing)} (target sha={args.sha[:12]}).",
        flush=True,
    )
    return 1


def update_release_manifest(
    repo: str,
    tag: str,
    title: str,
    source_repo: str,
    source_ref: str,
    updates: dict[str, dict[str, str]],
    max_attempts: int = 5,
    verify_delay_sec: float = 1.0,
) -> tuple[bool, str]:
    """Merge target entries into the release body and re-merge if overwritten concurrently."""
    last_err = ""
    jitter_seed = sum(ord(ch) for key in sorted(updates.keys()) for ch in key) % 7

    for attempt in range(1, max_attempts + 1):
        latest_body = fetch_release_body(repo, tag)
        merged = parse_manifest(latest_body or "")
        for target, entry in updates.items():
            merged[target] = dict(entry)
        final_body = render_release_body(
            manifest=merged,
            source_repo=source_repo,
            source_ref=source_ref,
            tag=tag,
            release_repo=repo,
        )

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
            tmp.write(final_body)
            notes_path = tmp.name
        try:
            edit_res = _run_gh(
                [
                    "gh",
                    "release",
                    "edit",
                    tag,
                    "--repo",
                    repo,
                    "--title",
                    title,
                    "--notes-file",
                    notes_path,
                    "--prerelease",
                ],
                check=False,
            )
        finally:
            if os.path.exists(notes_path):
                os.remove(notes_path)

        if edit_res.returncode != 0:
            last_err = edit_res.stderr.strip() or f"exit code {edit_res.returncode}"
            if attempt < max_attempts:
                backoff = verify_delay_sec + (jitter_seed * 0.15) + (attempt * 0.5)
                print(
                    f"::warning::gh release edit attempt {attempt}/{max_attempts} failed ({last_err}); retrying...",
                    flush=True,
                )
                if backoff > 0:
                    time.sleep(backoff)
            continue

        # Re-read after a short pause so a concurrent edit from another lane is detected and merged.
        if verify_delay_sec > 0:
            time.sleep(verify_delay_sec)
        confirmed_body = fetch_release_body(repo, tag)
        confirmed = parse_manifest(confirmed_body or "")
        if all(confirmed.get(target) == entry for target, entry in updates.items()):
            return True, ""

        last_err = "concurrent release body update overwrote target manifest entries"
        if attempt < max_attempts:
            backoff = (jitter_seed * 0.2) + (attempt * 0.5)
            print(
                f"::warning::Release manifest update was overwritten concurrently (attempt {attempt}/{max_attempts}); re-merging...",
                flush=True,
            )
            if backoff > 0:
                time.sleep(backoff)

    return False, last_err


def cmd_publish(args: argparse.Namespace) -> int:
    """Upload one or more target assets to the rolling pre-release and update its manifest table."""
    asset_pairs = parse_asset_specs(args.asset)
    if not asset_pairs:
        print("::error::No --asset entries provided for rolling release publish", file=sys.stderr)
        return 1

    for _, path in asset_pairs:
        if not os.path.isfile(path):
            print(f"::error::Release asset file not found: {path}", file=sys.stderr)
            return 1

    release_title = args.title.strip() or default_release_title(args.tag)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
    target_updates: dict[str, dict[str, str]] = {}
    for target, path in asset_pairs:
        target_updates[target] = {
            "asset": os.path.basename(path),
            "sha": args.sha,
            "build_number": args.build_number,
            "updated_at": now_utc,
        }

    existing_body = fetch_release_body(args.repo, args.tag)
    manifest = parse_manifest(existing_body or "")
    for target, entry in target_updates.items():
        manifest[target] = dict(entry)

    new_body = render_release_body(
        manifest=manifest,
        source_repo=args.source_repo,
        source_ref=args.source_ref,
        tag=args.tag,
        release_repo=args.repo,
    )
    ensure_release_exists(args.repo, args.tag, release_title, new_body)

    upload_files = [path for _, path in asset_pairs]
    upload_ok = False
    last_err = ""
    for attempt in range(1, 4):
        try:
            res = subprocess.run(
                ["gh", "release", "upload", args.tag, *upload_files, "--repo", args.repo, "--clobber"],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if res.returncode == 0:
                upload_ok = True
                break
            last_err = res.stderr.strip() or f"exit code {res.returncode}"
        except subprocess.TimeoutExpired:
            last_err = "timed out after 90s"
        print(f"::warning::gh release upload attempt {attempt}/3 failed ({last_err}); retrying...", flush=True)
    if not upload_ok:
        print(f"::error::gh release upload failed after 3 attempts: {last_err}", file=sys.stderr)
        return 1

    ok, edit_err = update_release_manifest(
        repo=args.repo,
        tag=args.tag,
        title=release_title,
        source_repo=args.source_repo,
        source_ref=args.source_ref,
        updates=target_updates,
    )
    if not ok:
        print(f"::error::gh release edit failed: {edit_err}", file=sys.stderr)
        return 1

    uploaded_names = ", ".join(os.path.basename(p) for p in upload_files)
    print(f"Published {uploaded_names} to rolling release '{args.tag}' ({args.sha[:12]}).", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish or check rolling pre-release assets.")
    parser.add_argument("--mode", required=True, choices=["check", "publish"])
    parser.add_argument("--repo", required=True, help="Target GitHub repository (owner/repo)")
    parser.add_argument("--tag", default="nightly", help="Rolling release tag name")
    parser.add_argument("--title", default="", help="Optional release title (defaults by tag)")
    parser.add_argument("--source-repo", default="musescore/MuseScore")
    parser.add_argument("--source-ref", default="main")
    parser.add_argument("--sha", required=True, help="Full or short commit SHA")
    parser.add_argument("--build-number", default="")
    parser.add_argument("--targets", default="", help="Comma-separated target names for check mode")
    parser.add_argument("--asset", action="append", default=[], help="target=filepath pair for publish mode")
    args = parser.parse_args(argv)

    if args.mode == "check":
        return cmd_check(args)
    return cmd_publish(args)


if __name__ == "__main__":
    raise SystemExit(main())
