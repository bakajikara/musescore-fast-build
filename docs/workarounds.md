# Workarounds & Compatibility Patches

This document tracks workarounds currently applied in `musescore-fast-build` to address bugs or limitations in external toolchains, GitHub-hosted runners, or upstream build scripts. Each entry notes why it exists and when it can safely be removed.

## 1. `lld-link.exe` Windows SxS manifest corruption (`ms_asmv1:level`)

- **Where**:
  - `scripts/upstream_cmake_configure.py` (`rewrite_cmake_args`, `_run_direct_fallback`)
- **What**:
  - Appends `/MANIFESTUAC:NO` to `CMAKE_EXE_LINKER_FLAGS` when `lld-link.exe` is used.
- **Why**:
  - LLVM `< 21.1.5` (`lld-link.exe` preinstalled on `windows-2025` runners) synthesizes an internal `trustInfo` block in the `urn:schemas-microsoft-com:asm.v1` namespace and merges it with MuseScore's `app_win.manifest.in` (`urn:schemas-microsoft-com:asm.v3`), producing `<ms_asmv1:requestedExecutionLevel ms_asmv1:level="asInvoker" .../>`. Windows Side-by-Side rejects prefixed `level` attributes at launch (`ERROR_SXS_CANT_GEN_ACTCTX`).
  - Upstream references: `llvm/llvm-project#120394`, `cmake/cmake#27064`.
- **When removable**:
  - Once GitHub's Windows runner images ship LLVM `>= 21.1.5`, `/MANIFESTUAC:NO` is no longer required.

## 2. Dynamic compiler `.ExtraFiles` discovery for FASTBuild distributed workers

- **Where**:
  - `scripts/resolve_msvc_extra_files.py` (Windows)
  - `.github/workflows/build_linux.yml` (`gcc -print-prog-name` + `command -v` resolution for `as`, `cc1`, `cc1plus`)
  - `cmd/fbuild-unity-order/main.go` (`-compiler-extra-files`)
- **What**:
  - Windows: resolves MSVC compiler runtime DLL dependencies (`c1xx.dll`, etc.) via `dumpbin /dependents` and injects them into `Compiler_C` / `Compiler_CXX` `.ExtraFiles`.
  - Linux: resolves absolute paths to `as`, `cc1`, `cc1plus` and injects them into `Compiler_C` / `Compiler_CXX` `.ExtraFiles`.
- **Why**:
  - CMake's FASTBuild generator does not enumerate all transitive compiler runtime files required when distributing `cl.exe` or `gcc`/`g++` to remote `FBuildWorker` nodes (and `gcc -print-prog-name=as` returns bare `as`, which FASTBuild rejects unless resolved to `/usr/bin/as`).
- **When removable**:
  - When CMake's FASTBuild generator automatically collects complete compiler `.ExtraFiles` for current Visual Studio and GCC toolchains.

## 3. CMake FASTBuild generator & LightCache adjustments

- **Where**:
  - `cmd/fbuild-unity-order/main.go`
  - `scripts/upstream_cmake_configure.py` (`CMAKE_UNITY_BUILD=OFF`, `CMAKE_FASTBUILD_USE_LIGHTCACHE=OFF`, `CMAKE_FASTBUILD_DISABLE_OUTPUT_PRECHECK_EXEC=ON`, `MUSE_COMPILE_USE_PCH=OFF`)
- **What**:
  - Materializes `Unity()` files in CMake's `target_sources` order, rewrites `ObjectList`-owned `.obj`/`.o` references inside `Exec()` / `Alias()`, forces `CMAKE_UNITY_BUILD=OFF` (so per-target `UNITY_BUILD` works without dragging third-party targets into unity builds), disables FASTBuild LightCache (`OFF`), disables Exec output prechecks, and disables PCH (`-DMUSE_COMPILE_USE_PCH=OFF`) on Linux/GCC.
- **Why**:
  - Works around CMake 4.x FASTBuild generator edge cases on MuseScore's large CMake graph, avoids LightCache cache-miss regressions under MSVC, and avoids GCC `.gch` precompiled headers that break FASTBuild distributed compilation and caching.
- **When removable**:
  - When CMake's FASTBuild generator and FASTBuild handle MuseScore's build graph, LightCache, and GCC PCH natively without regressions.

## 4. Isolating volatile-macro and `qrc_*.cpp` files from Unity TUs

- **Where**:
  - `cmd/fbuild-unity-order/main.go` (`volatileMacroRe`, `isQrcGeneratedSource`)
- **What**:
  - Excludes `.cpp` files referencing `__DATE__`, `__TIME__`, `MUSE_APP_BUILD_NUMBER`, or `CMAKE_BUILD_NUMBER` from Unity files so they compile standalone.
  - Also excludes Qt `rcc`-generated `qrc_*.cpp` files from Unity files.
- **Why**:
  - Volatile-macro isolation prevents per-run build-number changes from invalidating neighboring unrelated `.cpp` files in the same Unity translation unit.
  - `qrc_*.cpp` isolation works around CMake's FASTBuild generator grouping multiple `qrc_*.cpp` files into a single `Unity()` file, which causes `redefinition of qt_resource_data / {anonymous}::initializer` compile errors under GCC.
- **When removable**:
  - Volatile-macro isolation: if upstream MuseScore marks those files with `SKIP_UNITY_BUILD_INCLUSION` in `CMakeLists.txt`.
  - `qrc_*.cpp` isolation: once CMake's FASTBuild generator respects Qt's `SKIP_UNITY_BUILD_INCLUSION` on `qrc_*.cpp` targets natively.

## 5. Deterministic Qt `rcc` timestamps (`SOURCE_DATE_EPOCH`)

- **Where**:
  - `.github/workflows/build_windows.yml`, `.github/workflows/build_linux.yml`, and `.github/workflows/build_macos.yml` (`env.SOURCE_DATE_EPOCH: "1700000000"`)
- **What**:
  - Fixes `SOURCE_DATE_EPOCH` globally for the workflows.
- **Why**:
  - Qt's `rcc` embeds file mtimes into generated `qrc_*.cpp` files unless `SOURCE_DATE_EPOCH` is set, causing unnecessary FASTBuild cache misses on fresh checkouts/tarball extractions.
- **When removable**:
  - If upstream sets `SOURCE_DATE_EPOCH` or passes deterministic flags to `rcc` by default.

## 6. Upstream `install-qt-action` pinning & CMake Presets / legacy `ninja_build.sh` shim

- **Where**:
  - `.github/workflows/build_windows.yml` and `.github/workflows/build_linux.yml` (`aqtsource` / `py7zrversion` on `jurplel/install-qt-action@v4`)
  - `scripts/upstream_cmake_configure.py` (`rewrite_cmake_args`, `filter_windows_build_bat`, `cmd_shim_cmake`)
- **What**:
  - Pins `aqtsource` and `py7zrversion` to git URLs matching upstream workflows (`aqtinstall#1000`).
  - Intercepts upstream `cmake --fresh --preset <ci-*>` (and legacy `ninja_build.sh` `-GNinja`) invocations, appends `-G FASTBuild` plus FASTBuild cache/linker/single-arch overrides, skips `cmake --build`, `cmake --install`, `prepare_appdir.sh`, and `make_appimage.sh` during the configure-only pass, and on Windows filters `build.bat` to invoke the `cmake` shim via `CALL` and skip redundant `setup_vs_env.bat` calls.
- **When removable**:
  - `aqtsource`/`py7zrversion` can be removed once upstream workflows drop them.
  - Legacy `ninja_build.sh` / `--arch` / `make_release_channel_env.sh` / `applebuild` compatibility can be removed once all active release and feature branches (such as `4.7`) have adopted upstream `musescore/MuseScore#36224` (`CMakePresets.json`).

## 7. Ubuntu 24.04 runner CMake fallback & `apt` `.deb` archive cache

- **Where**:
  - `.github/workflows/build_linux.yml` (`CMAKE_FALLBACK_VERSION: "4.5.2"`, `APT_CACHE_DIR`)
- **What**:
  - Downloads and caches Kitware CMake `4.5.2` into `meta` cache whenever the preinstalled system `cmake` does not advertise the `FASTBuild` generator.
  - Redirects `apt`'s `Dir::Cache::archives` to a cached directory (`apt-linux-ubuntu2404-*`) with short HTTP timeouts (`20s`).
- **Why**:
  - GitHub's `ubuntu-24.04` image currently ships CMake `3.31.6` (FASTBuild generator requires CMake `>= 4.2`).
  - GitHub `ubuntu-24.04` runners hosted on Azure occasionally throttle `azure.archive.ubuntu.com` to ~150 KB/s, causing `setup.sh` `apt-get install` (~150 MB) to stall for 5+ minutes without a local `.deb` cache.
- **When removable**:
  - CMake fallback automatically becomes a no-op once GitHub's `ubuntu-24.04` (or newer) image ships CMake `>= 4.2` with the `FASTBuild` generator.
  - The `apt` `.deb` cache remains optional and self-maintaining (`apt-get autoclean`), and can be removed if Ubuntu mirror speeds on Azure runners stabilize.

## 8. `framework/testing/environment.cpp` static-init link ordering for GTest binaries

- **Where**:
  - `cmd/fbuild-unity-order/main.go` (`isTestingEnvironmentPath`, `prioritizeTestEnvInObjectList`, `prioritizeTestEnvInExecutable`)
- **What**:
  - Moves any `ObjectList` or source entry containing `framework/testing/environment.cpp` to the front of `Executable().Libraries` and `ObjectList().CompilerInputFiles`.
- **Why**:
  - CMake's FASTBuild generator emits `ObjectList` aliases in hash/map order rather than `add_executable` source order. MuseScore's test suites rely on `muse/framework/testing/environment.cpp` initializing `Environment::m_postInit` / `m_dependencyModules` before suite-level `static SuiteEnvironment` objects register their callbacks in `src/.../tests/environment.cpp`; linking them in reverse order causes a Static Initialization Order Fiasco (SIOF) that wipes `ScoreRW::rootPath()`.
- **When removable**:
  - If upstream changes `muse::testing::Environment` static members to function-local statics (Construct-On-First-Use idiom) or CMake's FASTBuild generator preserves exact `target_sources` link order across `ObjectList`s.

## 9. macOS Swift QuickLook extension disabled under FASTBuild (`MUE_BUILD_MACOS_INTEGRATION=OFF`)

- **Where**:
  - `.github/workflows/build_macos.yml` (`--extra-cmake-arg=-DMUE_BUILD_MACOS_INTEGRATION=OFF` and `package_macos_target`)
- **What**:
  - Disables `src/macos_integration` (Finder QuickLook preview `.appex`) during CMake FASTBuild configure, and strips the `.appex` lines from `buildscripts/packaging/macOS/package.sh` before packaging when the `.appex` bundle is absent.
- **Why**:
  - CMake's `FASTBuild` generator does not support `enable_language(Swift)` (`Swift language not supported by "FASTBuild" generator`).
- **When removable**:
  - Once CMake adds Swift support to the `FASTBuild` generator (or if upstream makes `package.sh` guard `.appex` signing/deployment automatically).

## 10. macOS AppleClang SDK include order, `-Wno-gnu-line-marker`, and `.ClangRewriteIncludes = false`

- **Where**:
  - `cmd/fbuild-unity-order/main.go` (`sanitizeMacOSCompilerOptions`, `-clang-no-rewrite-includes`)
  - `.github/workflows/build_macos.yml` (`-clang-no-rewrite-includes`)
- **What**:
  - Strips bare `-isystem/-I <MacOSX.sdk>/usr/include` flags from FASTBuild `.CompilerOptions`.
  - Injects `-Wno-gnu-line-marker` before `-c` on macOS AppleClang `.CompilerOptions`.
  - Sets `.ClangRewriteIncludes = false` on `Compiler_C` and `Compiler_CXX`, while leaving `Compiler_OBJC` / `Compiler_OBJCXX` at default `true` and cloning `Compiler_C_Rewrite` / `Compiler_CXX_Rewrite` (`.ClangRewriteIncludes = true`) for `ObjectList` / `Library` blocks compiling `.m`/`.mm` or `-fobjc-arc` sources.
- **Why**:
  - CMake's FASTBuild generator passes explicit `-isystem <MacOSX.sdk>/usr/include` (e.g. via `Qt::PrintSupport` → CUPS) ahead of AppleClang's implicit `<MacOSX.sdk>/usr/include/c++/v1`, causing libc++ `<cstddef>`/`<cstdio>` include-order failures.
  - FASTBuild compiles from a separate preprocessed output containing `# 1 "..." 1 3` GNU line markers, which fails under AppleClang for third-party targets with `-Wpedantic -Werror` (such as `mnxdom`).
  - FASTBuild's default `.ClangRewriteIncludes = true` invokes `clang -E -frewrite-includes`, which preserves unused `#define` directives verbatim in the preprocessed stream. Because `muse_framework_config.h` defines `MUSE_APP_BUILD_NUMBER` and `MUSE_APP_REVISION` (only expanded in `baseapplication.cpp`), every build-number bump or commit busted ~291 unrelated objects on macOS. Disabling `-frewrite-includes` switches C/C++ compiles to standard `-E` (matching GCC/MSVC), stripping unused `#define` lines so only `baseapplication.cpp` misses. Objective-C(++) targets (such as `vst3sdk`'s `module_mac.mm`, compiled through `Compiler_CXX` with `-fobjc-arc`) keep `-frewrite-includes` because plain `-E` breaks `#if __has_feature(objc_arc)` bridged-cast guards.
- **When removable**:
  - SDK include stripping and `-Wno-gnu-line-marker`: when CMake's FASTBuild generator filters implicit SDK `usr/include` paths and FASTBuild/upstream handles preprocessed line markers cleanly.
  - `.ClangRewriteIncludes = false`: if upstream splits `MUSE_APP_BUILD_NUMBER`/`MUSE_APP_REVISION` out of `muse_framework_config.h` into a dedicated header included only by `baseapplication.cpp`.

## 11. macOS Tailscale MagicDNS reset & `HTTPServer.server_bind` reverse-DNS bypass

- **Where**:
  - `.github/workflows/build_macos.yml` (`args: --accept-dns=false` and `networksetup -setdnsservers Ethernet Empty`)
  - `scripts/shard_sync.py` and `scripts/elect_coordinator.py` (`ReusableThreadingHTTPServer.server_bind`)
- **What**:
  - Disables Tailscale MagicDNS and clears macOS `Ethernet` DNS overrides immediately after `tailscale/github-action@v4`.
  - Overrides `HTTPServer.server_bind()` to skip `socket.getfqdn()`.
- **Why**:
  - `tailscale/github-action@v4` unconditionally runs `networksetup -setdnsservers Ethernet 100.100.100.100` on macOS whenever MagicDNS is enabled on the tailnet, breaking external DNS resolution (`api.github.com`) and stalling reverse-DNS `getfqdn()` lookups during HTTP server startup.
- **When removable**:
  - When `tailscale/github-action` respects `--accept-dns=false` on macOS without mutating `Ethernet` DNS settings.
