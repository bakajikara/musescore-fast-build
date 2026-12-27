package main

import (
  "os"
  "path/filepath"
  "strings"
  "testing"
)

func writeTestFile(t *testing.T, path string, content string) {
  t.Helper()
  if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
    t.Fatalf("mkdir %s: %v", path, err)
  }
  if err := os.WriteFile(path, []byte(content), 0644); err != nil {
    t.Fatalf("write %s: %v", path, err)
  }
}

func TestReuseUnchangedLibsStandaloneObjectListsAndPrivateExecs(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanCpp := filepath.Join(root, "src", "engraving", "score.cpp")
  directCpp := filepath.Join(root, "src", "palette", "paletteprovider.cpp")
  indirectHdr := filepath.Join(root, "src", "project", "exportdialogmodel.h")
  indirectCpp := filepath.Join(root, "src", "project", "exportdialog.cpp")
  nonMacroCpp := filepath.Join(root, "src", "custom", "custom.cpp")
  qmlResCpp := filepath.Join(curDir, "src", "engraving", ".rcc", "qmlcache", "Score_qml.cpp")
  remoteQmlCpp := filepath.Join(curDir, "src", "engraving", ".rcc", "qmlcache", "Remote_qml.cpp")
  projQmlCpp := filepath.Join(curDir, "src", "project", ".rcc", "qmlcache", "Export_qml.cpp")

  // engraving includes muse_framework_config.h but never references the changed macros.
  writeTestFile(t, cleanCpp, "#include \"muse_framework_config.h\"\n#ifdef MUSE_MODULE_AUDIO\nint score() { return 1; }\n#endif\n")
  // palette directly checks a changed macro from app_config.h.
  writeTestFile(t, directCpp, "#include \"app_config.h\"\n#ifdef MUE_CONFIGURATION_IS_APPPORTABLE\nint pal() { return 2; }\n#endif\n")
  // project transitively includes a header that checks a changed macro.
  writeTestFile(t, indirectHdr, "#include \"app_config.h\"\n#ifdef MUE_CONFIGURATION_IS_APPPORTABLE\nstruct ExportDialogModel { int p; };\n#endif\n")
  writeTestFile(t, indirectCpp, "#include \"exportdialogmodel.h\"\nint expfn() { return 3; }\n")
  // custom includes a non-macro generated header that changed, triggering whole-header fallback.
  writeTestFile(t, nonMacroCpp, "#include \"nonmacro_cfg.h\"\nint custom() { return 5; }\n")

  // Pure macro config headers (matching app_config.h and muse_framework_config.h).
  writeTestFile(t, filepath.Join(prevDir, "app_config.h"), "/* App */\n#define MUE_CONFIGURATION_IS_APP 1\n/* #undef MUE_CONFIGURATION_IS_APPPORTABLE */\n")
  writeTestFile(t, filepath.Join(curDir, "app_config.h"), "/* App */\n/* #undef MUE_CONFIGURATION_IS_APP */\n#define MUE_CONFIGURATION_IS_APPPORTABLE 1\n")
  writeTestFile(t, filepath.Join(prevDir, "muse", "framework", "muse_framework_config.h"), "#define MUSE_MODULE_AUDIO 1\n#define MUSE_MODULE_UPDATE 1\n/* #undef WIN_PORTABLE */\n")
  writeTestFile(t, filepath.Join(curDir, "muse", "framework", "muse_framework_config.h"), "#define MUSE_MODULE_AUDIO 1\n/* #undef MUSE_MODULE_UPDATE */\n#define WIN_PORTABLE 1\n")

  // Non-macro generated header forces whole-header taint fallback.
  writeTestFile(t, filepath.Join(prevDir, "nonmacro_cfg.h"), "struct NonMacroCfg { int x; };\n")
  writeTestFile(t, filepath.Join(curDir, "nonmacro_cfg.h"), "struct NonMacroCfg { double x; };\n")

  // Previous build has .lib for static libraries (no intermediate .obj needed, matching
  // Secondary shard uploads) and .obj + generated .cpp for the local standalone ObjectList.
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "engraving.lib"), "ENGRAVING_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "palette", "palette.lib"), "PALETTE_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "project", "project.lib"), "PROJECT_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "custom", "custom.lib"), "CUSTOM_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "Score_qml.obj"), "QML_RES_OBJ_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", ".rcc", "qmlcache", "Score_qml.cpp"), "int qml_res() { return 4; }\n")
  writeTestFile(t, filepath.Join(prevDir, "src", "project", ".rcc", "qmlcache", "Export_qml.cpp"), "int exp_qml() { return 6; }\n")

  bff := strings.Join([]string{
    "  Exec( 'cc_engraving_remote_qml' )",
    "  {",
    "    .ExecExecutable = 'qmlcachegen.exe'",
    "    .ExecOutput = '" + filepath.ToSlash(remoteQmlCpp) + "'",
    "  }",
    "  Exec( 'cc_engraving_local_qml' )",
    "  {",
    "    .ExecExecutable = 'qmlcachegen.exe'",
    "    .ExecOutput = '" + filepath.ToSlash(qmlResCpp) + "'",
    "  }",
    "  Exec( 'cc_project_qml' )",
    "  {",
    "    .ExecExecutable = 'qmlcachegen.exe'",
    "    .ExecOutput = '" + filepath.ToSlash(projQmlCpp) + "'",
    "  }",
    "  ObjectList( 'engraving-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(cleanCpp) + "', '" + filepath.ToSlash(remoteQmlCpp) + "' }",
    "  }",
    "  Library( 'engraving' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving", "engraving.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'engraving-objs' }",
    "  }",
    "  ObjectList( 'palette-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "palette")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(directCpp) + "' }",
    "  }",
    "  Library( 'palette' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "palette", "palette.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'palette-objs' }",
    "  }",
    "  ObjectList( 'project-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(indirectCpp) + "', '" + filepath.ToSlash(projQmlCpp) + "' }",
    "  }",
    "  Library( 'project' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project", "project.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'project-objs' }",
    "  }",
    "  ObjectList( 'custom-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "custom")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(nonMacroCpp) + "' }",
    "  }",
    "  Library( 'custom' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "custom", "custom.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'custom-objs' }",
    "  }",
    "  ObjectList( 'engraving_qml_res' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(qmlResCpp) + "' }",
    "  }",
  }, "\n")

  writeTestFile(t, filepath.Join(prevDir, "fbuild.raw.bff"), bff)

  res, err := rewriteBFFWithOptions(bff, curDir, rewriteOptions{
    decoupleCompileLibs: true,
    reuseLibsFrom:       prevDir,
    reuseRepoRoot:       root,
  })
  if err != nil {
    t.Fatalf("rewriteBFFWithOptions failed: %v", err)
  }

  if res.reusedLibs != 1 {
    t.Fatalf("expected 1 reused lib (engraving), got %d\nBFF:\n%s", res.reusedLibs, res.bffContent)
  }
  if res.reusedObjLists != 1 {
    t.Fatalf("expected 1 reused standalone objlist (engraving_qml_res), got %d\nBFF:\n%s", res.reusedObjLists, res.bffContent)
  }
  if res.reusedExecs != 2 {
    t.Fatalf("expected 2 reused private Execs (cc_engraving_remote_qml, cc_engraving_local_qml), got %d\nBFF:\n%s", res.reusedExecs, res.bffContent)
  }

  if !strings.Contains(res.bffContent, "Alias( 'engraving' )") {
    t.Fatalf("expected engraving Library to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'engraving_qml_res' )") {
    t.Fatalf("expected engraving_qml_res ObjectList to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'cc_engraving_remote_qml' )") {
    t.Fatalf("expected cc_engraving_remote_qml Exec to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'cc_engraving_local_qml' )") {
    t.Fatalf("expected cc_engraving_local_qml Exec to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Exec( 'cc_project_qml' )") {
    t.Fatalf("expected cc_project_qml Exec to remain active for unreused project:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'palette' )") {
    t.Fatalf("expected palette Library to remain un-reused due to changed macro use:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'project' )") {
    t.Fatalf("expected project Library to remain un-reused due to transitive changed macro use:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'custom' )") {
    t.Fatalf("expected custom Library to remain un-reused due to non-macro header diff:\n%s", res.bffContent)
  }

  gotLib, err := os.ReadFile(filepath.Join(curDir, "src", "engraving", "engraving.lib"))
  if err != nil || string(gotLib) != "ENGRAVING_LIB_BYTES" {
    t.Fatalf("expected reused engraving.lib on disk, got %q (err=%v)", string(gotLib), err)
  }
  gotObj, err := os.ReadFile(filepath.Join(curDir, "src", "engraving", "Score_qml.obj"))
  if err != nil || string(gotObj) != "QML_RES_OBJ_BYTES" {
    t.Fatalf("expected reused Score_qml.obj on disk, got %q (err=%v)", string(gotObj), err)
  }
}

func TestReuseWithRelativeBffDirAndMixedPaths(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanCpp := filepath.Join(root, "src", "engraving", "score.cpp")
  relQmlCpp := "src/engraving/.rcc/qmlcache/Score_qml.cpp"
  absQmlCpp := filepath.Join(curDir, filepath.FromSlash(relQmlCpp))

  writeTestFile(t, cleanCpp, "int score() { return 1; }\n")
  // Simulate a Secondary-shard QML library: only the .lib was uploaded to prevDir, not the .cpp.
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "engraving_qml.lib"), "ENGRAVING_QML_LIB")
  if err := os.MkdirAll(curDir, 0755); err != nil {
    t.Fatalf("mkdir curDir: %v", err)
  }

  bff := strings.Join([]string{
    "  Exec( 'cc_engraving_qml' )",
    "  {",
    "    .ExecExecutable = 'qmlcachegen.exe'",
    "    .ExecOutput = '" + filepath.ToSlash(absQmlCpp) + "'",
    "  }",
    "  ObjectList( 'engraving_qml-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = 'src/engraving'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(cleanCpp) + "', '" + relQmlCpp + "' }",
    "  }",
    "  Library( 'engraving_qml' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = 'src/engraving/engraving_qml.lib'",
    "    .LibrarianAdditionalInputs = { 'engraving_qml-objs' }",
    "  }",
  }, "\n")

  writeTestFile(t, filepath.Join(prevDir, "fbuild.raw.bff"), bff)

  origWD, err := os.Getwd()
  if err != nil {
    t.Fatalf("getwd: %v", err)
  }
  defer func() {
    _ = os.Chdir(origWD)
  }()
  if err := os.Chdir(curDir); err != nil {
    t.Fatalf("chdir curDir: %v", err)
  }

  res, err := rewriteBFFWithOptions(bff, ".", rewriteOptions{
    decoupleCompileLibs: true,
    reuseLibsFrom:       prevDir,
    reuseRepoRoot:       root,
  })
  if err != nil {
    t.Fatalf("rewriteBFFWithOptions failed: %v", err)
  }

  if res.reusedLibs != 1 {
    t.Fatalf("expected remote-shard QML lib to be reused with bffDir='.', got %d\nBFF:\n%s", res.reusedLibs, res.bffContent)
  }
  if res.reusedExecs != 1 {
    t.Fatalf("expected qmlcachegen Exec to be reused with mixed relative/absolute paths, got %d\nBFF:\n%s", res.reusedExecs, res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'cc_engraving_qml' )") {
    t.Fatalf("expected cc_engraving_qml Exec to be replaced by Alias:\n%s", res.bffContent)
  }
}

func TestReuseBatchEquivalenceForQmlTypeRegistrar(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanTypeReg := filepath.Join(curDir, "src", "engraving", "engraving_qml_qmltyperegistrations.cpp")
  usedTypeReg := filepath.Join(curDir, "src", "appshell", "appshell_qml_qmltyperegistrations.cpp")
  flagTypeReg := filepath.Join(curDir, "src", "custom", "custom_qml_qmltyperegistrations.cpp")

  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "engraving_qml_qmltyperegistrations.cpp"), "void qml_register_types_MuseScore_Engraving() {}\n")
  writeTestFile(t, filepath.Join(prevDir, "src", "appshell", "appshell_qml_qmltyperegistrations.cpp"), "#include \"muse_update_model.h\"\nvoid qml_register_types_MuseScore_AppShell() {}\n")
  writeTestFile(t, filepath.Join(prevDir, "src", "custom", "custom_qml_qmltyperegistrations.cpp"), "void qml_register_types_MuseScore_Custom() {}\n")

  // CMake's root clean.bat lists every generated file for deletion and must never taint targets.
  writeTestFile(t, filepath.Join(prevDir, "clean.bat"), "del /f /q src\\engraving\\engraving_qml_qmltyperegistrations.cpp\ndel /f /q muse\\update\\a.gen\n")
  writeTestFile(t, filepath.Join(curDir, "clean.bat"), "del /f /q src\\engraving\\engraving_qml_qmltyperegistrations.cpp\n")

  // Renamed cc-<hash>.bat where only --foreign-types removes unused muse_update_metatypes.json.
  writeTestFile(t, filepath.Join(prevDir, "cc-1111aaaa.bat"), "qmltyperegistrar.exe --foreign-types=qt6muse_ui_relwithdebinfo_metatypes.json,qt6muse_update_relwithdebinfo_metatypes.json -o engraving_qml_qmltyperegistrations.cpp\ntype nul > _fbuild_dummy/cc-1111aaaa.fbuild-cc-out\n")
  writeTestFile(t, filepath.Join(curDir, "cc-2222bbbb.bat"), "qmltyperegistrar.exe --foreign-types=qt6muse_ui_relwithdebinfo_metatypes.json -o engraving_qml_qmltyperegistrations.cpp\ntype nul > _fbuild_dummy/cc-2222bbbb.fbuild-cc-out\n")

  // Renamed cc-<hash>.bat removing muse_update when generated file actually references muse_update.
  writeTestFile(t, filepath.Join(prevDir, "cc-3333aaaa.bat"), "qmltyperegistrar.exe --foreign-types=qt6muse_ui_relwithdebinfo_metatypes.json,qt6muse_update_relwithdebinfo_metatypes.json -o appshell_qml_qmltyperegistrations.cpp\n")
  writeTestFile(t, filepath.Join(curDir, "cc-4444bbbb.bat"), "qmltyperegistrar.exe --foreign-types=qt6muse_ui_relwithdebinfo_metatypes.json -o appshell_qml_qmltyperegistrations.cpp\n")

  // Batch script with a non-foreign-types flag change must stay rejected.
  writeTestFile(t, filepath.Join(prevDir, "cc-5555aaaa.bat"), "qmltyperegistrar.exe --major-version=4 -o custom_qml_qmltyperegistrations.cpp\n")
  writeTestFile(t, filepath.Join(curDir, "cc-6666bbbb.bat"), "qmltyperegistrar.exe --major-version=5 -o custom_qml_qmltyperegistrations.cpp\n")

  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "engraving_qml.lib"), "ENGRAVING_QML")
  writeTestFile(t, filepath.Join(prevDir, "src", "appshell", "appshell_qml.lib"), "APPSHELL_QML")
  writeTestFile(t, filepath.Join(prevDir, "src", "custom", "custom_qml.lib"), "CUSTOM_QML")

  bff := strings.Join([]string{
    "  ObjectList( 'engraving_qml-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(cleanTypeReg) + "' }",
    "  }",
    "  Library( 'engraving_qml' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving", "engraving_qml.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'engraving_qml-objs' }",
    "  }",
    "  ObjectList( 'appshell_qml-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "appshell")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(usedTypeReg) + "' }",
    "  }",
    "  Library( 'appshell_qml' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "appshell", "appshell_qml.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'appshell_qml-objs' }",
    "  }",
    "  ObjectList( 'custom_qml-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "custom")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(flagTypeReg) + "' }",
    "  }",
    "  Library( 'custom_qml' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "custom", "custom_qml.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'custom_qml-objs' }",
    "  }",
  }, "\n")

  writeTestFile(t, filepath.Join(prevDir, "fbuild.raw.bff"), bff)

  res, err := rewriteBFFWithOptions(bff, curDir, rewriteOptions{
    reuseLibsFrom: prevDir,
    reuseRepoRoot: root,
  })
  if err != nil {
    t.Fatalf("rewriteBFFWithOptions failed: %v", err)
  }

  if res.reusedLibs != 1 {
    t.Fatalf("expected 1 reused lib (engraving_qml), got %d (rejects=%s)\nBFF:\n%s", res.reusedLibs, res.reuseRejects, res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'engraving_qml' )") {
    t.Fatalf("expected engraving_qml to be reused:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'appshell_qml' )") {
    t.Fatalf("expected appshell_qml to stay un-reused because it references removed foreign module:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'custom_qml' )") {
    t.Fatalf("expected custom_qml to stay un-reused because --major-version changed:\n%s", res.bffContent)
  }
}

func TestActiveStatsExcludeReusedTargets(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanCpp := filepath.Join(root, "src", "clean", "clean.cpp")
  dirtyCpp := filepath.Join(root, "src", "dirty", "dirty.cpp")
  writeTestFile(t, cleanCpp, "int clean() { return 1; }\n")
  writeTestFile(t, dirtyCpp, "#include \"app_config.h\"\n#ifdef MUE_CONFIGURATION_IS_APPPORTABLE\nint dirty() { return 2; }\n#endif\n")
  writeTestFile(t, filepath.Join(prevDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APP 1\n/* #undef MUE_CONFIGURATION_IS_APPPORTABLE */\n")
  writeTestFile(t, filepath.Join(curDir, "app_config.h"), "/* #undef MUE_CONFIGURATION_IS_APP */\n#define MUE_CONFIGURATION_IS_APPPORTABLE 1\n")
  writeTestFile(t, filepath.Join(prevDir, "src", "clean", "clean.lib"), "CLEAN_LIB")
  writeTestFile(t, filepath.Join(prevDir, "src", "dirty", "dirty.lib"), "DIRTY_LIB")

  bff := strings.Join([]string{
    "  ObjectList( 'clean-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "clean")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(cleanCpp) + "' }",
    "  }",
    "  Library( 'clean' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "clean", "clean.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'clean-objs' }",
    "  }",
    "  ObjectList( 'dirty-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "dirty")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(dirtyCpp) + "' }",
    "  }",
    "  Library( 'dirty' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "dirty", "dirty.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'dirty-objs' }",
    "  }",
    "  Executable( 'app' )",
    "  {",
    "    .Linker = 'lld-link.exe'",
    "    .LinkerOutput = '" + filepath.ToSlash(filepath.Join(curDir, "app.exe")) + "'",
    "    .Libraries = { 'clean', 'dirty' }",
    "  }",
    "  Alias( 'all' )",
    "  {",
    "    .Targets = { 'app' }",
    "  }",
  }, "\n")

  writeTestFile(t, filepath.Join(prevDir, "fbuild.raw.bff"), bff)

  res, err := rewriteBFFWithOptions(bff, curDir, rewriteOptions{
    reuseLibsFrom: prevDir,
    reuseRepoRoot: root,
  })
  if err != nil {
    t.Fatalf("rewriteBFFWithOptions failed: %v", err)
  }

  if res.totalObjects != 2 || res.totalLibraries != 2 {
    t.Fatalf("expected totals=2/2, got %d/%d", res.totalObjects, res.totalLibraries)
  }
  if res.activeObjects != 1 || res.activeLibraries != 1 {
    t.Fatalf("expected active=1/1 after reusing clean lib, got %d/%d", res.activeObjects, res.activeLibraries)
  }
}

func TestReuseRejectsTaintedAutogenGeneratedCppAndChangedOptions(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanHdr := filepath.Join(root, "src", "clean", "clean.h")
  taintedHdr := filepath.Join(root, "src", "project", "exportdialogmodel.h")
  optCpp := filepath.Join(root, "src", "opt", "opt.cpp")
  unityCleanCpp := filepath.Join(root, "src", "unitymod", "a.cpp")
  unityExcludedCpp := filepath.Join(root, "src", "unitymod", "excluded_tainted.cpp")

  writeTestFile(t, cleanHdr, "struct Clean {};\n")
  writeTestFile(t, taintedHdr, "#include \"app_config.h\"\n#ifdef MUE_CONFIGURATION_IS_APPPORTABLE\nstruct ExportDialogModel {};\n#endif\n")
  writeTestFile(t, optCpp, "int opt() { return 0; }\n")
  writeTestFile(t, unityCleanCpp, "#include \"app_config.h\"\nint a() { return 1; }\n")
  writeTestFile(t, unityExcludedCpp, "#include \"app_config.h\"\n#ifdef MUE_CONFIGURATION_IS_APPPORTABLE\nint b() { return 2; }\n#endif\n")

  writeTestFile(t, filepath.Join(prevDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APP 1\n/* #undef MUE_CONFIGURATION_IS_APPPORTABLE */\n")
  writeTestFile(t, filepath.Join(curDir, "app_config.h"), "/* #undef MUE_CONFIGURATION_IS_APP */\n#define MUE_CONFIGURATION_IS_APPPORTABLE 1\n")

  // Identical AutogenInfo.json for project, but its listed header uses a changed macro.
  autogenJSON := "{\"HEADERS\":[[\"" + filepath.ToSlash(taintedHdr) + "\",\"MU\",\"EWIEGA46WW/moc_exportdialogmodel.cpp\"]],\"SOURCES\":[]}\n"
  writeTestFile(t, filepath.Join(prevDir, "CMakeFiles", "project_autogen.dir", "AutogenInfo.json"), autogenJSON)
  writeTestFile(t, filepath.Join(curDir, "CMakeFiles", "project_autogen.dir", "AutogenInfo.json"), autogenJSON)

  // Identical AutogenInfo.json for clean target.
  cleanAutogenJSON := "{\"HEADERS\":[[\"" + filepath.ToSlash(cleanHdr) + "\",\"MU\",\"EWIEGA46WW/moc_clean.cpp\"]],\"SOURCES\":[]}\n"
  writeTestFile(t, filepath.Join(prevDir, "CMakeFiles", "clean_autogen.dir", "AutogenInfo.json"), cleanAutogenJSON)
  writeTestFile(t, filepath.Join(curDir, "CMakeFiles", "clean_autogen.dir", "AutogenInfo.json"), cleanAutogenJSON)

  // Build-time generated qmltyperegistrations.cpp exists only in prevDir and includes taintedHdr.
  qmlTypeRegCur := filepath.Join(curDir, "src", "project", "project_qmltyperegistrations.cpp")
  qmlTypeRegPrev := filepath.Join(prevDir, "src", "project", "project_qmltyperegistrations.cpp")
  writeTestFile(t, qmlTypeRegPrev, "#include \"exportdialogmodel.h\"\nvoid reg() {}\n")

  writeTestFile(t, filepath.Join(prevDir, "src", "project", "project_moc.lib"), "PROJECT_MOC")
  writeTestFile(t, filepath.Join(prevDir, "src", "clean", "clean_moc.lib"), "CLEAN_MOC")
  writeTestFile(t, filepath.Join(prevDir, "src", "project", "project_qmlreg.lib"), "PROJECT_QMLREG")
  writeTestFile(t, filepath.Join(prevDir, "src", "opt", "opt.lib"), "OPT_LIB")
  writeTestFile(t, filepath.Join(prevDir, "src", "unitymod", "unitymod.lib"), "UNITY_LIB")

  buildBFF := func(optFlags string) string {
    return strings.Join([]string{
      "  Exec( 'exec_qmlreg' )",
      "  {",
      "    .ExecExecutable = 'qmltyperegistrar.exe'",
      "    .ExecOutput = '" + filepath.ToSlash(qmlTypeRegCur) + "'",
      "  }",
      "  ObjectList( 'project-moc-objs' )",
      "  {",
      "    .Compiler = 'Compiler_CXX'",
      "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
      "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project")) + "'",
      "    .CompilerInputFiles = { '" + filepath.ToSlash(filepath.Join(curDir, "src", "project", "project_autogen", "mocs_compilation.cpp")) + "' }",
      "  }",
      "  Library( 'project_moc' )",
      "  {",
      "    .Librarian = 'lib.exe'",
      "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project", "project_moc.lib")) + "'",
      "    .LibrarianAdditionalInputs = { 'project-moc-objs' }",
      "  }",
      "  ObjectList( 'clean-moc-objs' )",
      "  {",
      "    .Compiler = 'Compiler_CXX'",
      "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
      "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "clean")) + "'",
      "    .CompilerInputFiles = { '" + filepath.ToSlash(filepath.Join(curDir, "src", "clean", "clean_autogen", "mocs_compilation.cpp")) + "' }",
      "  }",
      "  Library( 'clean_moc' )",
      "  {",
      "    .Librarian = 'lib.exe'",
      "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "clean", "clean_moc.lib")) + "'",
      "    .LibrarianAdditionalInputs = { 'clean-moc-objs' }",
      "  }",
      "  ObjectList( 'project-qmlreg-objs' )",
      "  {",
      "    .Compiler = 'Compiler_CXX'",
      "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
      "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project")) + "'",
      "    .CompilerInputFiles = { '" + filepath.ToSlash(qmlTypeRegCur) + "' }",
      "  }",
      "  Library( 'project_qmlreg' )",
      "  {",
      "    .Librarian = 'lib.exe'",
      "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project", "project_qmlreg.lib")) + "'",
      "    .LibrarianAdditionalInputs = { 'project-qmlreg-objs' }",
      "  }",
      "  ObjectList( 'opt-objs' )",
      "  {",
      "    .Compiler = 'Compiler_CXX'",
      "    .CompilerOptions = '" + optFlags + "'",
      "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "opt")) + "'",
      "    .CompilerInputFiles = { '" + filepath.ToSlash(optCpp) + "' }",
      "  }",
      "  Library( 'opt' )",
      "  {",
      "    .Librarian = 'lib.exe'",
      "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "opt", "opt.lib")) + "'",
      "    .LibrarianAdditionalInputs = { 'opt-objs' }",
      "  }",
      "  Unity( 'unitymod-unity' )",
      "  {",
      "    .UnityOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "CMakeFiles", "unitymod.dir", "Unity")) + "'",
      "    .UnityOutputPattern = 'unity_0.cxx'",
      "    .UnityInputFiles = { '" + filepath.ToSlash(unityCleanCpp) + "', '" + filepath.ToSlash(unityExcludedCpp) + "' }",
      "    .UnityInputExcludedFiles = { '" + filepath.ToSlash(unityExcludedCpp) + "' }",
      "  }",
      "  ObjectList( 'unitymod-objs' )",
      "  {",
      "    .Compiler = 'Compiler_CXX'",
      "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
      "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "unitymod")) + "'",
      "    .CompilerInputUnity = { 'unitymod-unity' }",
      "  }",
      "  Library( 'unitymod' )",
      "  {",
      "    .Librarian = 'lib.exe'",
      "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "unitymod", "unitymod.lib")) + "'",
      "    .LibrarianAdditionalInputs = { 'unitymod-objs' }",
      "  }",
    }, "\n")
  }

  prevBFF := buildBFF("/nologo /DAPP_MODE /c \"%1\" /Fo\"%2\"")
  curBFF := buildBFF("/nologo /DPORTABLE_MODE /c \"%1\" /Fo\"%2\"")
  writeTestFile(t, filepath.Join(prevDir, "fbuild.raw.bff"), prevBFF)

  res, err := rewriteBFFWithOptions(curBFF, curDir, rewriteOptions{
    reuseLibsFrom: prevDir,
    reuseRepoRoot: root,
  })
  if err != nil {
    t.Fatalf("rewriteBFFWithOptions failed: %v", err)
  }

  // Only clean_moc and unitymod (excluded tainted file is not part of its unity) should be reused.
  if res.reusedLibs != 2 {
    t.Fatalf("expected 2 reused libs (clean_moc, unitymod), got %d\nBFF:\n%s", res.reusedLibs, res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'clean_moc' )") {
    t.Fatalf("expected clean_moc to be reused:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'unitymod' )") {
    t.Fatalf("expected unitymod to be reused (tainted file was excluded from Unity):\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'project_moc' )") {
    t.Fatalf("expected project_moc to stay un-reused due to tainted autogen header:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'project_qmlreg' )") {
    t.Fatalf("expected project_qmlreg to stay un-reused due to generated cpp including tainted header:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'opt' )") {
    t.Fatalf("expected opt to stay un-reused due to changed CompilerOptions:\n%s", res.bffContent)
  }
}
