# musescore-fast-build

Fast distributed CI build and test workflows for MuseScore across **Windows**, **Linux**, and **macOS**, separated from the fork repository so `main` and PR branches stay untouched.

## Workflows

| Workflow | File | Targets / Purpose | Default Runners |
| :--- | :--- | :--- | :--- |
| **Build: All** | [`.github/workflows/build_all.yml`](.github/workflows/build_all.yml) | Builds all selected Windows, Linux, and macOS packages (plus optional `utest`/`vtest`) in one run within GitHub Free's 20-runner limit, with dynamic `Reinforce` workers | `15` Win/Linux + `5` macOS (`+5` bonus) |
| **Build: Windows** | [`.github/workflows/build_windows.yml`](.github/workflows/build_windows.yml) | `windows_x64` (standalone), `windows_portable` (PortableApps ZIP) | `20` (`K=8` coordinators) |
| **Build: Linux** | [`.github/workflows/build_linux.yml`](.github/workflows/build_linux.yml) | `linux_x64` (AppImage), `utest` (Unit Tests), `vtest` (Visual Tests AppImage) | `20` (`K=8` coordinators) |
| **Build: macOS** | [`.github/workflows/build_macos.yml`](.github/workflows/build_macos.yml) | `macos_arm64` (Apple Silicon DMG), `macos_x64` (Intel DMG) | `5` (`K=5` coordinators) |
| **Check: Unit Tests** | [`.github/workflows/check_utest.yml`](.github/workflows/check_utest.yml) | Builds and runs CTest unit tests distributed across Linux runners | `20` (`K=8` coordinators) |
| **Check: Visual Tests** | [`.github/workflows/check_vtest.yml`](.github/workflows/check_vtest.yml) | Builds `vtest` AppImage and compares rendered scores against `nightly` reference PNGs (or a custom ref) | `20` (`K=8` coordinators) |
| **Scheduled: Daily Warmup** | [`.github/workflows/scheduled.yml`](.github/workflows/scheduled.yml) | Daily `musescore/MuseScore@main` warmup, cache refresh, VTest reference PNG update, and `nightly` pre-release publish | `15` Win/Linux + `5` macOS (`+5` bonus) |
| **Reinforce Workers** | [`.github/workflows/reinforce.yml`](.github/workflows/reinforce.yml) | Automatically spawns up to 5 bonus Linux/Windows `FBuildWorker` nodes once the 5-node macOS lane finishes | up to `5` |

## Architecture & Optimizations

- **Sharded K-Coordinator FASTBuild over Tailscale**: Uses CMake's `FASTBuild` generator (`-G FASTBuild`) with fast linkers (`lld-link.exe` on Windows, `mold` on Linux), standard object caching, deterministic `rcc` timestamps (`SOURCE_DATE_EPOCH`), and symmetric GitHub-hosted runners over Tailscale (automatically falls back to `1` node if Tailscale secrets are not configured).
  - [`scripts/elect_coordinator.py`](scripts/elect_coordinator.py): Benchmarks runner CPU speed over Tailscale TCP `31267`, elects the top `K` fast-arriving VMs as sharded Coordinators (rank 1 = Primary, ranks `2..K` = Secondaries) with ±15% median-clamped shard weights, assigns remaining nodes as work-stealing `FBuildWorker`s, and morphs finished Coordinators into `FBuildWorker`s to help remaining shards.
  - [`cmd/fbuild-unity-order`](cmd/fbuild-unity-order/main.go): Materializes `Unity()` files in CMake's `target_sources` order, isolates volatile-macro (`__DATE__`/`__TIME__`/`MUSE_APP_BUILD_NUMBER`) and `qrc_*.cpp` files out of Unity TUs, materializes cached `lrelease` `.qm` files in-process, injects compiler `.ExtraFiles`, decouples compile-time/autogen `.PreBuildDependencies` from upstream static libraries, wraps `cmake_autogen` Execs with `autogen-cache`, partitions static libraries across `K` weighted shards, reuses unchanged static libraries across sequential targets on the same runner, and emits a link-only Phase 3 BFF (`fbuild-link.bff`).
  - [`scripts/shard_sync.py`](scripts/shard_sync.py): Streams compressed static library archives and cache deltas from Secondary Coordinators to Primary and broadcasts completion over Tailscale TCP `31265`.
  - [`scripts/bonus_workers.py`](scripts/bonus_workers.py): Dynamically discovers `Reinforce` bonus workers over Tailscale and registers them into pre-reserved `/etc/hosts` (or Windows `hosts`) `fbn-bonus-*.fbn` slots mid-build.
  - [`cmd/fbuild-progress`](cmd/fbuild-progress/main.go): Streams `[done/total]` per-shard progress counters while preserving `FBuild`'s exit code.
- **Upstream CMake Presets & legacy branch compatibility**:
  - [`scripts/upstream_cmake_configure.py`](scripts/upstream_cmake_configure.py): Runs upstream Windows/Linux/macOS CI build scripts (`CMakePresets.json` `--fresh --preset ci-*` as well as legacy `ninja_build.sh` on older branches such as `4.7`) under a configure shim that injects `-G FASTBuild` and FASTBuild/linker/single-arch overrides while skipping `--build`, `--install`, `prepare_appdir.sh`, and `make_appimage.sh` during the configure pass.
  - [`scripts/upstream_setup.py`](scripts/upstream_setup.py): Runs filtered upstream Windows `setup.bat` while reusing cached PortableApps Launcher downloads.
  - [`scripts/resolve_msvc_extra_files.py`](scripts/resolve_msvc_extra_files.py): Discovers MSVC compiler DLL dependencies dynamically via `dumpbin /dependents` for distributed workers.
- **Direct Qt, `apt`, AppDir runtime, and unified `meta` caches**:
  - Caches extracted Qt directories directly via `actions/cache` (and Ubuntu `.deb` archives on Linux) to avoid redundant downloads.
  - [`scripts/cmake_skeleton_cache.py`](scripts/cmake_skeleton_cache.py): Caches pre-build CMake configure skeletons (`skeleton.tar`, speculatively extracted in parallel with source tarball downloads), shared SoundFont assets, Windows `vcvars64.bat` environment diffs, and `lrelease` `.qm` translations, patching `BUILD_NUMBER` and `MUSESCORE_REVISION` in place on cache hits.
  - [`cmd/qmlcachegen-cache`](cmd/qmlcachegen-cache/main.go) & [`cmd/autogen-cache`](cmd/autogen-cache/main.go): Cache Qt `qmlcachegen`, `AUTOMOC`, and `AUTOUIC` outputs across runs.
  - [`scripts/appdir_runtime_cache.py`](scripts/appdir_runtime_cache.py): Caches `linuxdeploy` / Qt runtime libraries and rpaths for fast Linux AppImage repacking.
  - Prebuilt Go helpers, FASTBuild, CMake fallback (Linux/macOS), and packaging tools live in the unified `meta` cache.
- **Parallel tarball source fetch**: Resolves all non-doc submodules from `.gitmodules` and fetches `MuseScore`, submodule tarballs, and this repository's helper scripts concurrently.
- **Bounded base + branch-delta FASTBuild caches**: Base branches (`main`, `4.7`) keep bounded full FASTBuild caches (`512 MiB` for Release targets on Windows/Linux/macOS, `1024 MiB` for Linux Debug `utest`/`vtest`), while feature branches overlay and save only delta objects (`256 MiB` LRU cap) via [`scripts/fbuild_delta_cache.py`](scripts/fbuild_delta_cache.py). Unchanged runs skip saving, and superseded cache generations are pruned automatically.
- **Distributed Unit & Visual Testing**: [`scripts/dist_test_runner.py`](scripts/dist_test_runner.py) distributes CTest suites (`utest`) and score-rendering visual tests (`vtest`) across runners, generating HTML visual diff reports against `nightly` reference PNGs (or a specified reference branch/commit).
- **Rolling pre-releases**: [`scripts/rolling_release.py`](scripts/rolling_release.py) publishes built packages (`Windows-x86_64.zip`, `Windows-Portable-x86_64.zip`, `Linux-x86_64.AppImage`, `macOS-arm64.dmg`, `macOS-x86_64.dmg`, plus `Linux-vtest.AppImage` and `vtest-reference-pngs.tar.gz`) to `nightly` or any custom `release_tag` with direct download links and an empty `release-empty` target branch so auto-generated source archives stay minimal.

See [`docs/workarounds.md`](docs/workarounds.md) for external toolchain/upstream workarounds and their removal conditions.

## Usage

Run any workflow from the GitHub Actions tab or via `gh`:

```bash
# Build all default desktop packages (Windows x64/Portable, Linux AppImage, macOS arm64/x64)
gh workflow run build_all.yml -f ref=my-branch

# Build all desktop packages and publish to a custom rolling pre-release tag
gh workflow run build_all.yml -f ref=my-branch -f release_tag=my-branch

# Build individual platforms
gh workflow run build_windows.yml -f ref=my-branch -f windows_x64=true -f windows_portable=true
gh workflow run build_linux.yml -f ref=my-branch -f linux_x64=true
gh workflow run build_macos.yml -f ref=my-branch -f macos_arm64=true -f macos_x64=true

# Run distributed Unit Tests or Visual Tests on Linux
gh workflow run check_utest.yml -f ref=my-branch
gh workflow run check_vtest.yml -f ref=my-branch
```

Common inputs across build/check workflows:
- `ref`: Branch, tag, or commit SHA to build/test (default: `main`).
- `repository`: Target `owner/repo` (blank = `<owner>/MuseScore`).
- `nodes`: Total runners to allocate (`1`–`20` on Windows/Linux, `1`–`5` on macOS; falls back to `1` if Tailscale secrets are unset).
- `coordinators`: Number of sharded FASTBuild coordinators `K` (`1`–`nodes`; default: `8` on Windows/Linux, `5` on macOS).
- `release_tag`: Pre-release tag to publish packages to (blank = upload Actions artifacts with 7-day retention).
- `base_ref`: Fallback cache base branch (blank = auto-detected from Qt version: `6.10.*` -> `4.7`, otherwise `main`).
- `qt_version`: Optional Qt version override (normally read from the target commit's upstream workflow).
- `clean_cache` / `skip_fbuild_cache`: Bypass all caches or only the FASTBuild C++ object cache.

## Optional distributed compilation (Tailscale)

To enable multi-node FASTBuild distribution across GitHub-hosted runners, add two Actions repository secrets from a Tailscale OAuth client (`Keys -> Auth Keys -> Write`, scoped to `tag:ci`):

- `TS_OAUTH_CLIENT_ID`
- `TS_OAUTH_SECRET`

In the tailnet Grants policy, define `tag:ci` and allow traffic between `tag:ci` runners:

```json
{
  "src": ["tag:ci"],
  "dst": ["tag:ci"],
  "ip":  ["*"]
}
```

Without these secrets, workflows skip Tailscale and run a single-node FASTBuild build.

## Scheduled warmup & nightly pre-release

[`.github/workflows/scheduled.yml`](.github/workflows/scheduled.yml) runs daily at 00:37 UTC (09:37 JST) against `musescore/MuseScore@main`. It runs the Windows (`15` nodes) -> Linux (`15` nodes) lane in parallel with macOS (`5` nodes) to stay within GitHub Free's 20-runner cap, dispatches up to `5` bonus `Reinforce` workers once macOS finishes, refreshes all base caches and VTest reference PNGs, and publishes built archives to the rolling `nightly` pre-release. If `main` has not moved since the latest warmup cache (< 5 days old) and all `nightly` assets already match that commit SHA, unchanged OS lanes are skipped automatically.
