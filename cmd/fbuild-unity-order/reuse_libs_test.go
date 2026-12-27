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

func TestReuseUnchangedLibsAndStandaloneObjectLists(t *testing.T) {
  root := t.TempDir()
  curDir := filepath.Join(root, "build.release")
  prevDir := filepath.Join(root, "build.release.prev")

  cleanCpp := filepath.Join(root, "src", "engraving", "score.cpp")
  directCpp := filepath.Join(root, "src", "palette", "paletteprovider.cpp")
  indirectHdr := filepath.Join(root, "src", "project", "exportdialogmodel.h")
  indirectCpp := filepath.Join(root, "src", "project", "exportdialog.cpp")
  qmlResCpp := filepath.Join(root, "src", "engraving", "qml_res.cpp")

  writeTestFile(t, cleanCpp, "#include <vector>\nint score() { return 1; }\n")
  writeTestFile(t, directCpp, "#include \"app_config.h\"\nint pal() { return 2; }\n")
  writeTestFile(t, indirectHdr, "#include \"app_config.h\"\nstruct ExportDialogModel {};\n")
  writeTestFile(t, indirectCpp, "#include \"exportdialogmodel.h\"\nint expfn() { return 3; }\n")
  writeTestFile(t, qmlResCpp, "int qml_res() { return 4; }\n")

  // Simulate differing generated app_config.h between windows_x64 and windows_portable.
  writeTestFile(t, filepath.Join(prevDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APP 1\n")
  writeTestFile(t, filepath.Join(curDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APPPORTABLE 1\n")

  // Previous build has .lib for static libraries (no intermediate .obj needed, matching
  // Secondary shard uploads) and .obj for the standalone ObjectList.
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "engraving.lib"), "ENGRAVING_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "palette", "palette.lib"), "PALETTE_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "project", "project.lib"), "PROJECT_LIB_BYTES")
  writeTestFile(t, filepath.Join(prevDir, "src", "engraving", "qml_res.obj"), "QML_RES_OBJ_BYTES")

  bff := strings.Join([]string{
    "  ObjectList( 'engraving-objs' )",
    "  {",
    "    .Compiler = 'Compiler_CXX'",
    "    .CompilerOptions = '/nologo /c \"%1\" /Fo\"%2\"'",
    "    .CompilerOutputPath = '" + filepath.ToSlash(filepath.Join(curDir, "src", "engraving")) + "'",
    "    .CompilerInputFiles = { '" + filepath.ToSlash(cleanCpp) + "' }",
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
    "    .CompilerInputFiles = { '" + filepath.ToSlash(indirectCpp) + "' }",
    "  }",
    "  Library( 'project' )",
    "  {",
    "    .Librarian = 'lib.exe'",
    "    .LibrarianOutput = '" + filepath.ToSlash(filepath.Join(curDir, "src", "project", "project.lib")) + "'",
    "    .LibrarianAdditionalInputs = { 'project-objs' }",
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
  if res.reusedHardlinks != 2 {
    t.Fatalf("expected 2 hardlinked files, got %d", res.reusedHardlinks)
  }

  if !strings.Contains(res.bffContent, "Alias( 'engraving' )") {
    t.Fatalf("expected engraving Library to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Alias( 'engraving_qml_res' )") {
    t.Fatalf("expected engraving_qml_res ObjectList to be replaced by Alias:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'palette' )") {
    t.Fatalf("expected palette Library to remain un-reused due to direct app_config.h include:\n%s", res.bffContent)
  }
  if !strings.Contains(res.bffContent, "Library( 'project' )") {
    t.Fatalf("expected project Library to remain un-reused due to transitive app_config.h include:\n%s", res.bffContent)
  }

  gotLib, err := os.ReadFile(filepath.Join(curDir, "src", "engraving", "engraving.lib"))
  if err != nil || string(gotLib) != "ENGRAVING_LIB_BYTES" {
    t.Fatalf("expected reused engraving.lib on disk, got %q (err=%v)", string(gotLib), err)
  }
  gotObj, err := os.ReadFile(filepath.Join(curDir, "src", "engraving", "qml_res.obj"))
  if err != nil || string(gotObj) != "QML_RES_OBJ_BYTES" {
    t.Fatalf("expected reused qml_res.obj on disk, got %q (err=%v)", string(gotObj), err)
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
  writeTestFile(t, taintedHdr, "#include \"app_config.h\"\nstruct ExportDialogModel {};\n")
  writeTestFile(t, optCpp, "int opt() { return 0; }\n")
  writeTestFile(t, unityCleanCpp, "int a() { return 1; }\n")
  writeTestFile(t, unityExcludedCpp, "#include \"app_config.h\"\nint b() { return 2; }\n")

  writeTestFile(t, filepath.Join(prevDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APP 1\n")
  writeTestFile(t, filepath.Join(curDir, "app_config.h"), "#define MUE_CONFIGURATION_IS_APPPORTABLE 1\n")

  // Identical AutogenInfo.json for project, but its listed header includes app_config.h.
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
