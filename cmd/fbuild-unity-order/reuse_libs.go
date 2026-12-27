package main

import (
  "bufio"
  "bytes"
  "encoding/json"
  "fmt"
  "io"
  "os"
  "path"
  "path/filepath"
  "regexp"
  "sort"
  "strings"
)

type reusePlan struct {
  reusedLibs         map[string]string
  reusedObjLists     map[string][]string
  reusedExecs        map[string]string
  changedMacros      []string
  changedWholeHdrs   []string
  rejectSummary      string
  changedGenFiles    int
  taintedHeaderCount int
  hardlinkedFiles    int
}

type rawBFFIndex struct {
  unities      map[string]string
  unitySpecs   map[string]unitySpec
  objLists     map[string]string
  objInputs    map[string][]string
  objUnities   map[string][]string
  libraries    map[string]string
  libOutputs   map[string]string
  libInputs    map[string][]string
  execByOutput map[string]rawExecInfo
  execByName   map[string]rawExecInfo
}

type rawExecInfo struct {
  name      string
  output    string
  block     string
  inputs    []string
  arguments string
}

type autogenInfoJSON struct {
  Headers [][]string `json:"HEADERS"`
  Sources [][]string `json:"SOURCES"`
}

var (
  includeLineRe   = regexp.MustCompile(`^\s*#\s*include\s*[<"]([^">]+)[">]`)
  defineLineRe    = regexp.MustCompile(`^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*(.*))?$`)
  undefLineRe     = regexp.MustCompile(`^\s*#\s*undef\s+([A-Za-z_][A-Za-z0-9_]*)\s*$`)
  cmakeUndefRe    = regexp.MustCompile(`^\s*/\*\s*#\s*undef\s+([A-Za-z_][A-Za-z0-9_]*)\s*\*/\s*$`)
  singleCommentRe = regexp.MustCompile(`^\s*(?://.*|/\*.*\*/)\s*$`)
)

func buildReusePlan(
  curRawBFF string,
  curBuildDir string,
  prevBuildDir string,
  repoRoot string,
  objFilesByList map[string][]string,
) (reusePlan, error) {
  plan := reusePlan{
    reusedLibs:     make(map[string]string),
    reusedObjLists: make(map[string][]string),
    reusedExecs:    make(map[string]string),
  }
  if strings.TrimSpace(prevBuildDir) == "" {
    return plan, nil
  }

  if absCur, err := filepath.Abs(curBuildDir); err == nil {
    curBuildDir = absCur
  }
  if absPrev, err := filepath.Abs(prevBuildDir); err == nil {
    prevBuildDir = absPrev
  }

  prevRawPath := filepath.Join(prevBuildDir, "fbuild.raw.bff")
  prevRawBytes, err := os.ReadFile(prevRawPath)
  if err != nil {
    return plan, nil
  }

  prevIdx, err := indexRawBFF(string(prevRawBytes), curBuildDir)
  if err != nil {
    return plan, fmt.Errorf("parse previous fbuild.raw.bff: %w", err)
  }
  curIdx, err := indexRawBFF(curRawBFF, curBuildDir)
  if err != nil {
    return plan, fmt.Errorf("parse current fbuild.bff: %w", err)
  }

  diffRes, err := diffGeneratedBuildFiles(
    curBuildDir,
    prevBuildDir,
    curIdx.execByOutput,
    prevIdx.execByOutput,
  )
  if err != nil {
    return plan, err
  }
  plan.changedGenFiles = len(diffRes.changedRel)

  changedMacros := make([]string, 0, len(diffRes.changedMacros))
  for macro := range diffRes.changedMacros {
    changedMacros = append(changedMacros, macro)
  }
  sort.Strings(changedMacros)
  plan.changedMacros = changedMacros

  changedWholeHdrs := make([]string, 0, len(diffRes.changedWholeHeaderBases))
  for hdr := range diffRes.changedWholeHeaderBases {
    changedWholeHdrs = append(changedWholeHdrs, hdr)
  }
  sort.Strings(changedWholeHdrs)
  plan.changedWholeHdrs = changedWholeHdrs

  changedMacroRe := compileWordSetRegex(changedMacros)
  changedBatFiles := collectChangedBatchFiles(curBuildDir, diffRes.changedRel)
  prevBatCache := make(map[string][]changedBatFile)

  taintedHeaders, err := computeTaintedHeaders(
    diffRes.changedWholeHeaderBases,
    diffRes.macroOnlyHeaderPaths,
    changedMacroRe,
    repoRoot,
    curBuildDir,
    prevBuildDir,
  )
  if err != nil {
    return plan, err
  }
  plan.taintedHeaderCount = len(taintedHeaders)

  markTaintedAutogenTargets(curBuildDir, taintedHeaders, changedMacroRe, diffRes.taintedAutogenDirs)

  includeScanCache := make(map[string]string)
  fileContentCache := make(map[string]bool)
  objRejectCache := make(map[string]string)
  firstBatDiag := ""

  isFileContentTainted := func(filePath string) bool {
    if len(taintedHeaders) == 0 && changedMacroRe == nil {
      return false
    }
    if !isScannableCodeExt(strings.ToLower(filepath.Ext(filePath))) {
      return false
    }
    key := normObjKey(filePath)
    if cached, ok := fileContentCache[key]; ok {
      return cached
    }
    tainted := fileIncludesHeaderOrMentionsMacro(filePath, taintedHeaders, changedMacroRe)
    fileContentCache[key] = tainted
    return tainted
  }

  sourceTaintReason := func(srcPath string) string {
    diskPath := resolveBuildOrRepoPath(srcPath, curBuildDir)
    normKey := normObjKey(diskPath)
    if cached, ok := includeScanCache[normKey]; ok {
      return cached
    }

    // Check generated files located inside the current build directory.
    if rel, ok := relUnderDir(diskPath, curBuildDir); ok {
      relLow := strings.ToLower(rel)
      if diffRes.changedRel[relLow] {
        reason := "changedGen:" + pathBase(rel)
        includeScanCache[normKey] = reason
        return reason
      }
      inAutogenDir := false
      for _, seg := range strings.Split(relLow, "/") {
        if strings.HasSuffix(seg, "_autogen") {
          inAutogenDir = true
          break
        }
      }
      for dirPrefix := range diffRes.taintedAutogenDirs {
        if strings.Contains(relLow, dirPrefix) {
          reason := "autogen:" + strings.TrimSuffix(dirPrefix, "/")
          includeScanCache[normKey] = reason
          return reason
        }
      }

      // If generated by an Exec node, verify the Exec block, wrapper script, and inputs match prev.
      curExec, hasCurExec := curIdx.execByOutput[normKey]
      if hasCurExec {
        prevExec, hasPrevExec := prevIdx.execByOutput[normKey]
        if !hasPrevExec || curExec.block != prevExec.block {
          reason := "execDiff:" + pathBase(rel)
          includeScanCache[normKey] = reason
          return reason
        }
        if execArgsReferenceChangedFile(curExec.arguments, curBuildDir, diffRes.changedRel) {
          reason := "execArg:" + pathBase(rel)
          includeScanCache[normKey] = reason
          return reason
        }
        for _, execInp := range curExec.inputs {
          inpDisk := resolveBuildOrRepoPath(execInp, curBuildDir)
          if inpRel, inBuild := relUnderDir(inpDisk, curBuildDir); inBuild && diffRes.changedRel[strings.ToLower(inpRel)] {
            reason := "execInpGen:" + pathBase(inpRel)
            includeScanCache[normKey] = reason
            return reason
          }
          scanPath := inpDisk
          if !isRegularFile(scanPath) {
            if prevInp, _, okMap := mapBuildOutputPath(execInp, curBuildDir, prevBuildDir); okMap && isRegularFile(prevInp) {
              scanPath = prevInp
            }
          }
          if isFileContentTainted(scanPath) {
            reason := "execInpCode:" + pathBase(scanPath)
            includeScanCache[normKey] = reason
            return reason
          }
        }
      }

      // Build-time generated sources do not exist yet in curBuildDir; inspect prevBuildDir copy.
      if !isRegularFile(diskPath) {
        prevDisk := filepath.Join(prevBuildDir, filepath.FromSlash(rel))
        if !inAutogenDir && !hasCurExec {
          if !isRegularFile(prevDisk) {
            reason := "noExecNoPrev:" + pathBase(rel)
            includeScanCache[normKey] = reason
            return reason
          }
          baseLow := strings.ToLower(pathBase(rel))
          for _, bat := range changedBatFiles {
            if !strings.Contains(bat.contentLow, baseLow) {
              continue
            }
            eq, diag := isEquivalentBatchInPrev(bat, baseLow, prevBuildDir, prevDisk, prevBatCache)
            if eq {
              continue
            }
            if firstBatDiag == "" && diag != "" {
              firstBatDiag = baseLow + " (" + bat.relSlash + "): " + diag
            }
            reason := "changedBat:" + pathBase(rel)
            includeScanCache[normKey] = reason
            return reason
          }
        }
        if isRegularFile(prevDisk) && isFileContentTainted(prevDisk) {
          reason := "prevGenCode:" + pathBase(rel)
          includeScanCache[normKey] = reason
          return reason
        }
        includeScanCache[normKey] = ""
        return ""
      }
    }

    reason := ""
    if isFileContentTainted(diskPath) {
      reason = "srcCode:" + pathBase(diskPath)
    }
    includeScanCache[normKey] = reason
    return reason
  }

  collectObjListSources := func(objName string) []string {
    allSources := make([]string, 0, len(curIdx.objInputs[objName]))
    allSources = append(allSources, curIdx.objInputs[objName]...)
    for _, uName := range curIdx.objUnities[objName] {
      spec := curIdx.unitySpecs[uName]
      excluded := make(map[string]bool, len(spec.excludedFiles))
      for _, f := range spec.excludedFiles {
        excluded[f] = true
      }
      for _, f := range spec.inputFiles {
        if !excluded[f] {
          allSources = append(allSources, f)
        }
      }
    }
    return allSources
  }

  objListRejectReason := func(objName string) string {
    if cached, ok := objRejectCache[objName]; ok {
      return cached
    }
    curBlock, okCur := curIdx.objLists[objName]
    prevBlock, okPrev := prevIdx.objLists[objName]
    if !okCur || !okPrev || curBlock != prevBlock {
      objRejectCache[objName] = "objBlockDiff"
      return "objBlockDiff"
    }

    for _, uName := range curIdx.objUnities[objName] {
      curU, okCU := curIdx.unities[uName]
      prevU, okPU := prevIdx.unities[uName]
      if !okCU || !okPU || curU != prevU {
        objRejectCache[objName] = "unityDiff"
        return "unityDiff"
      }
    }

    for _, src := range collectObjListSources(objName) {
      if reason := sourceTaintReason(src); reason != "" {
        objRejectCache[objName] = reason
        return reason
      }
    }

    objRejectCache[objName] = ""
    return ""
  }

  ownedByLib := make(map[string]string)
  libNames := make([]string, 0, len(curIdx.libraries))
  for libName := range curIdx.libraries {
    libNames = append(libNames, libName)
    for _, inp := range curIdx.libInputs[libName] {
      if _, isObj := curIdx.objLists[inp]; isObj {
        ownedByLib[inp] = libName
      }
    }
  }
  sort.Strings(libNames)

  rejectCounts := make(map[string]int)
  var rejectSamples []string
  recordLibReject := func(libName string, reason string) {
    kind := reason
    if idx := strings.IndexByte(reason, ':'); idx > 0 {
      kind = reason[:idx]
    }
    rejectCounts[kind]++
    if rejectCounts[kind] <= 2 {
      rejectSamples = append(rejectSamples, libName+"="+reason)
    }
  }

  // Identify and hardlink unchanged static Libraries.
  for _, libName := range libNames {
    curBlock := curIdx.libraries[libName]
    prevBlock, okPrev := prevIdx.libraries[libName]
    if !okPrev || curBlock != prevBlock {
      recordLibReject(libName, "libBlockDiff")
      continue
    }
    libOut := curIdx.libOutputs[libName]
    if libOut == "" {
      recordLibReject(libName, "noLibOut")
      continue
    }
    prevLibDisk, curLibDisk, okPaths := mapBuildOutputPath(libOut, curBuildDir, prevBuildDir)
    if !okPaths || !isRegularFile(prevLibDisk) {
      recordLibReject(libName, "missingPrevLib")
      continue
    }

    rejectReason := ""
    for _, inp := range curIdx.libInputs[libName] {
      if _, isObj := curIdx.objLists[inp]; isObj {
        if r := objListRejectReason(inp); r != "" {
          rejectReason = r
          break
        }
      } else if strings.HasSuffix(strings.ToLower(inp), ".obj") {
        // Direct .obj input not tied to a known ObjectList stays un-reused for safety.
        rejectReason = "directObjInput"
        break
      }
    }
    if rejectReason != "" {
      recordLibReject(libName, rejectReason)
      continue
    }

    if err := linkOrCopyFile(prevLibDisk, curLibDisk); err != nil {
      return plan, fmt.Errorf("reuse library %s: %w", libName, err)
    }
    plan.reusedLibs[libName] = libOut
    plan.hardlinkedFiles++
  }

  // Identify and hardlink unchanged standalone ObjectLists such as Qt QML OBJECT libraries.
  objNames := make([]string, 0, len(curIdx.objLists))
  for objName := range curIdx.objLists {
    if ownedByLib[objName] == "" {
      objNames = append(objNames, objName)
    }
  }
  sort.Strings(objNames)

  for _, objName := range objNames {
    if objListRejectReason(objName) != "" {
      continue
    }
    outs := objFilesByList[objName]
    if len(outs) == 0 {
      continue
    }
    type filePair struct {
      src string
      dst string
    }
    pairs := make([]filePair, 0, len(outs))
    allPresent := true
    for _, outObj := range outs {
      prevObjDisk, curObjDisk, okPaths := mapBuildOutputPath(outObj, curBuildDir, prevBuildDir)
      if !okPaths || !isRegularFile(prevObjDisk) {
        allPresent = false
        break
      }
      pairs = append(pairs, filePair{src: prevObjDisk, dst: curObjDisk})
    }
    if !allPresent {
      continue
    }
    for _, pair := range pairs {
      if err := linkOrCopyFile(pair.src, pair.dst); err != nil {
        return plan, fmt.Errorf("reuse object %s: %w", objName, err)
      }
      plan.hardlinkedFiles++
    }
    plan.reusedObjLists[objName] = outs
  }

  // Track which generated source files are only consumed by already-reused targets so
  // private qmlcachegen, rcc, and qmltyperegistrar Execs can be skipped cleanly.
  reusedSourceArtifact := make(map[string]string)
  activeSources := make(map[string]bool)
  for objName := range curIdx.objLists {
    ownerLib := ownedByLib[objName]
    reusedArtifact := ""
    if ownerLib != "" {
      reusedArtifact = plan.reusedLibs[ownerLib]
    } else if outs, ok := plan.reusedObjLists[objName]; ok && len(outs) > 0 {
      reusedArtifact = outs[0]
    }
    for _, src := range collectObjListSources(objName) {
      key := normObjKey(resolveBuildOrRepoPath(src, curBuildDir))
      if reusedArtifact != "" {
        if _, exists := reusedSourceArtifact[key]; !exists {
          reusedSourceArtifact[key] = reusedArtifact
        }
      } else {
        activeSources[key] = true
      }
    }
  }

  execNames := make([]string, 0, len(curIdx.execByName))
  for name := range curIdx.execByName {
    execNames = append(execNames, name)
  }
  sort.Strings(execNames)

  execRejectCounts := make(map[string]int)
  for _, execName := range execNames {
    curExec := curIdx.execByName[execName]
    if !isReusablePrivateExecOutput(curExec.output) {
      continue
    }
    outKey := normObjKey(resolveBuildOrRepoPath(curExec.output, curBuildDir))
    artifactPath, consumedByReused := reusedSourceArtifact[outKey]
    if !consumedByReused {
      execRejectCounts["notConsumed"]++
      continue
    }
    if activeSources[outKey] {
      execRejectCounts["stillActive"]++
      continue
    }
    prevExec, hasPrev := prevIdx.execByOutput[outKey]
    if !hasPrev || curExec.block != prevExec.block {
      execRejectCounts["execDiff"]++
      continue
    }
    if execArgsReferenceChangedFile(curExec.arguments, curBuildDir, diffRes.changedRel) {
      execRejectCounts["changedArg"]++
      continue
    }
    // Hardlink the generated .cpp when present locally; otherwise alias the reused .lib.
    prevOutDisk, curOutDisk, okPaths := mapBuildOutputPath(curExec.output, curBuildDir, prevBuildDir)
    if okPaths && isRegularFile(prevOutDisk) {
      if err := linkOrCopyFile(prevOutDisk, curOutDisk); err != nil {
        return plan, fmt.Errorf("reuse exec output %s: %w", execName, err)
      }
      plan.reusedExecs[execName] = curExec.output
      plan.hardlinkedFiles++
    } else {
      plan.reusedExecs[execName] = artifactPath
    }
  }

  if firstBatDiag != "" {
    fmt.Printf("fbuild-unity-order: reuse batch diff sample: %s\n", firstBatDiag)
  }
  plan.rejectSummary = formatRejectSummary(rejectCounts, rejectSamples, execRejectCounts)
  return plan, nil
}

func formatRejectSummary(
  libCounts map[string]int,
  libSamples []string,
  execCounts map[string]int,
) string {
  var parts []string
  if len(libCounts) > 0 {
    keys := make([]string, 0, len(libCounts))
    for k := range libCounts {
      keys = append(keys, k)
    }
    sort.Strings(keys)
    var items []string
    for _, k := range keys {
      items = append(items, fmt.Sprintf("%s=%d", k, libCounts[k]))
    }
    libPart := "libReject[" + strings.Join(items, ",") + "]"
    if len(libSamples) > 0 {
      libPart += "(" + strings.Join(libSamples, ",") + ")"
    }
    parts = append(parts, libPart)
  }
  if len(execCounts) > 0 {
    keys := make([]string, 0, len(execCounts))
    for k := range execCounts {
      keys = append(keys, k)
    }
    sort.Strings(keys)
    var items []string
    for _, k := range keys {
      items = append(items, fmt.Sprintf("%s=%d", k, execCounts[k]))
    }
    parts = append(parts, "execSkip["+strings.Join(items, ",")+"]")
  }
  return strings.Join(parts, "; ")
}

func isScannableCodeExt(ext string) bool {
  switch ext {
  case ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".inc", ".rc", ".mm", ".m":
    return true
  default:
    return false
  }
}

func isReusablePrivateExecOutput(out string) bool {
  if out == "" {
    return false
  }
  if isPrivateLibraryExecOutput(out) {
    return true
  }
  norm := strings.ToLower(strings.ReplaceAll(out, "\\", "/"))
  return strings.HasSuffix(norm, "_qmltyperegistrations.cpp")
}

func indexRawBFF(content string, buildDir string) (rawBFFIndex, error) {
  idx := rawBFFIndex{
    unities:      make(map[string]string),
    unitySpecs:   make(map[string]unitySpec),
    objLists:     make(map[string]string),
    objInputs:    make(map[string][]string),
    objUnities:   make(map[string][]string),
    libraries:    make(map[string]string),
    libOutputs:   make(map[string]string),
    libInputs:    make(map[string][]string),
    execByOutput: make(map[string]rawExecInfo),
    execByName:   make(map[string]rawExecInfo),
  }
  normalized := strings.ReplaceAll(content, "\r\n", "\n")
  lines := strings.Split(normalized, "\n")

  for i := 0; i < len(lines); {
    if m := unityHeaderRe.FindStringSubmatch(lines[i]); m != nil {
      name := m[2]
      blockEnd, err := findBlockEnd(lines, i+1)
      if err != nil {
        return idx, err
      }
      block := lines[i : blockEnd+1]
      spec, err := parseUnityBlock(name, lines[i+1:blockEnd+1])
      if err != nil {
        return idx, err
      }
      idx.unities[name] = normalizeBlockText(block)
      idx.unitySpecs[name] = spec
      i = blockEnd + 1
      continue
    }

    if m := objListStartRe.FindStringSubmatch(lines[i]); m != nil {
      name := m[2]
      blockEnd, err := findBlockEnd(lines, i+1)
      if err != nil {
        return idx, err
      }
      block := lines[i : blockEnd+1]
      inputs, err := parseArrayPropFromBlock(block, "CompilerInputFiles")
      if err != nil {
        return idx, err
      }
      unities, err := parseArrayPropFromBlock(block, "CompilerInputUnity")
      if err != nil {
        return idx, err
      }
      idx.objLists[name] = normalizeBlockText(block)
      idx.objInputs[name] = inputs
      idx.objUnities[name] = unities
      i = blockEnd + 1
      continue
    }

    if m := libraryStartRe.FindStringSubmatch(lines[i]); m != nil {
      name := m[2]
      blockEnd, err := findBlockEnd(lines, i+1)
      if err != nil {
        return idx, err
      }
      block := lines[i : blockEnd+1]
      outPath := parseStringPropFromBlock(block, "LibrarianOutput")
      inputs, err := parseArrayPropFromBlock(block, "LibrarianAdditionalInputs")
      if err != nil {
        return idx, err
      }
      idx.libraries[name] = normalizeBlockText(block)
      idx.libOutputs[name] = outPath
      idx.libInputs[name] = inputs
      i = blockEnd + 1
      continue
    }

    if m := execStartRe.FindStringSubmatch(lines[i]); m != nil {
      execName := m[2]
      blockEnd, err := findBlockEnd(lines, i+1)
      if err != nil {
        return idx, err
      }
      block := lines[i : blockEnd+1]
      outFile := parseStringPropFromBlock(block, "ExecOutput")
      if outFile != "" {
        inputs, err := parseArrayPropFromBlock(block, "ExecInput")
        if err != nil {
          return idx, err
        }
        singleInp := parseStringPropFromBlock(block, "ExecInput")
        if singleInp != "" {
          inputs = append(inputs, singleInp)
        }
        info := rawExecInfo{
          name:      execName,
          output:    outFile,
          block:     normalizeBlockText(block),
          inputs:    inputs,
          arguments: parseStringPropFromBlock(block, "ExecArguments"),
        }
        outKey := normObjKey(resolveBuildOrRepoPath(outFile, buildDir))
        idx.execByOutput[outKey] = info
        if execName != "" {
          idx.execByName[execName] = info
        }
      }
      i = blockEnd + 1
      continue
    }

    i++
  }

  return idx, nil
}

func normalizeBlockText(block []string) string {
  var sb strings.Builder
  for _, line := range block {
    trimmed := strings.TrimSpace(line)
    if trimmed == "" {
      continue
    }
    sb.WriteString(trimmed)
    sb.WriteByte('\n')
  }
  return sb.String()
}

type generatedDiffResult struct {
  changedRel              map[string]bool
  changedWholeHeaderBases map[string]bool
  changedMacros           map[string]bool
  macroOnlyHeaderPaths    map[string]bool
  taintedAutogenDirs      map[string]bool
}

func diffGeneratedBuildFiles(
  curBuildDir string,
  prevBuildDir string,
  curExecByOut map[string]rawExecInfo,
  prevExecByOut map[string]rawExecInfo,
) (generatedDiffResult, error) {
  res := generatedDiffResult{
    changedRel:              make(map[string]bool),
    changedWholeHeaderBases: make(map[string]bool),
    changedMacros:           make(map[string]bool),
    macroOnlyHeaderPaths:    make(map[string]bool),
    taintedAutogenDirs:      make(map[string]bool),
  }

  absCur, err := filepath.Abs(curBuildDir)
  if err != nil {
    return res, err
  }
  absPrev, err := filepath.Abs(prevBuildDir)
  if err != nil {
    return res, err
  }

  skipExts := map[string]bool{
    ".bff": true,
    ".obj": true,
    ".o":   true,
    ".lib": true,
    ".a":   true,
    ".pdb": true,
    ".exe": true,
    ".dll": true,
    ".qm":  true,
    ".fdb": true,
    ".log": true,
  }

  err = filepath.WalkDir(absCur, func(walkPath string, d os.DirEntry, walkErr error) error {
    if walkErr != nil {
      return nil
    }
    name := d.Name()
    if d.IsDir() {
      if name == "CMakeScratch" || name == "CMakeTmp" || strings.HasSuffix(name, "_autogen") {
        return filepath.SkipDir
      }
      return nil
    }

    rel, err := filepath.Rel(absCur, walkPath)
    if err != nil {
      return nil
    }
    relSlash := filepath.ToSlash(rel)
    relLow := strings.ToLower(relSlash)

    // Inside CMakeFiles, only compare AutogenInfo.json files so moc definition changes are caught.
    inCMakeFiles := strings.HasPrefix(relLow, "cmakefiles/") || strings.Contains(relLow, "/cmakefiles/")
    if inCMakeFiles {
      if strings.ToLower(name) != "autogeninfo.json" {
        return nil
      }
      prevPath := filepath.Join(absPrev, rel)
      if !filesEqualBytes(walkPath, prevPath) {
        res.changedRel[relLow] = true
        parentName := strings.ToLower(filepath.Base(filepath.Dir(walkPath)))
        if strings.HasSuffix(parentName, "_autogen.dir") {
          targetAutogen := strings.TrimSuffix(parentName, ".dir") + "/"
          res.taintedAutogenDirs[targetAutogen] = true
        }
      }
      return nil
    }

    ext := strings.ToLower(filepath.Ext(name))
    if skipExts[ext] {
      return nil
    }

    prevPath := filepath.Join(absPrev, rel)
    if !filesEqualBytes(walkPath, prevPath) {
      res.changedRel[relLow] = true
      if isHeaderExt(ext) {
        macros, macroOnly := tryDiffMacroOnlyHeader(walkPath, prevPath)
        if macroOnly {
          for _, m := range macros {
            res.changedMacros[m] = true
          }
          res.macroOnlyHeaderPaths[normObjKey(walkPath)] = true
        } else {
          res.changedWholeHeaderBases[strings.ToLower(name)] = true
        }
      }
    }
    return nil
  })
  if err != nil {
    return res, err
  }

  // Flag headers that existed in prevBuildDir but were removed in curBuildDir,
  // ignoring build-time headers produced by identical Exec nodes.
  _ = filepath.WalkDir(absPrev, func(walkPath string, d os.DirEntry, walkErr error) error {
    if walkErr != nil {
      return nil
    }
    name := d.Name()
    if d.IsDir() {
      if name == "CMakeFiles" || name == "CMakeScratch" || name == "CMakeTmp" || strings.HasSuffix(name, "_autogen") {
        return filepath.SkipDir
      }
      return nil
    }
    ext := strings.ToLower(filepath.Ext(name))
    if !isHeaderExt(ext) {
      return nil
    }
    rel, err := filepath.Rel(absPrev, walkPath)
    if err != nil {
      return nil
    }
    curPath := filepath.Join(absCur, rel)
    if !isRegularFile(curPath) {
      curKey := normObjKey(resolveBuildOrRepoPath(curPath, curBuildDir))
      prevExec, hasPrev := prevExecByOut[curKey]
      curExec, hasCur := curExecByOut[curKey]
      if hasPrev && hasCur && curExec.block == prevExec.block {
        return nil
      }
      relLow := strings.ToLower(filepath.ToSlash(rel))
      res.changedRel[relLow] = true
      res.changedWholeHeaderBases[strings.ToLower(name)] = true
    }
    return nil
  })

  return res, nil
}

// tryDiffMacroOnlyHeader compares two C/C++ generated headers and returns the changed
// macro identifiers when both files contain only macro definitions, undefs, and comments.
func tryDiffMacroOnlyHeader(curPath string, prevPath string) ([]string, bool) {
  curBytes, errCur := os.ReadFile(curPath)
  prevBytes, errPrev := os.ReadFile(prevPath)
  if errCur != nil || errPrev != nil {
    return nil, false
  }
  curMacros, okCur := parseMacroOnlyHeader(string(curBytes))
  prevMacros, okPrev := parseMacroOnlyHeader(string(prevBytes))
  if !okCur || !okPrev {
    return nil, false
  }

  diffSet := make(map[string]bool)
  for name, curVal := range curMacros {
    if prevVal, ok := prevMacros[name]; !ok || prevVal != curVal {
      diffSet[name] = true
    }
  }
  for name, prevVal := range prevMacros {
    if curVal, ok := curMacros[name]; !ok || curVal != prevVal {
      diffSet[name] = true
    }
  }

  changed := make([]string, 0, len(diffSet))
  for name := range diffSet {
    changed = append(changed, name)
  }
  sort.Strings(changed)
  return changed, true
}

func parseMacroOnlyHeader(content string) (map[string]string, bool) {
  macros := make(map[string]string)
  normalized := strings.ReplaceAll(content, "\r\n", "\n")
  lines := strings.Split(normalized, "\n")
  inBlockComment := false

  for _, rawLine := range lines {
    trimmed := strings.TrimSpace(rawLine)
    if inBlockComment {
      if idx := strings.Index(trimmed, "*/"); idx >= 0 {
        inBlockComment = false
        rest := strings.TrimSpace(trimmed[idx+2:])
        if rest != "" {
          return nil, false
        }
      }
      continue
    }
    if trimmed == "" {
      continue
    }
    if m := cmakeUndefRe.FindStringSubmatch(trimmed); m != nil {
      macros[m[1]] = "undef"
      continue
    }
    if singleCommentRe.MatchString(trimmed) {
      continue
    }
    if strings.HasPrefix(trimmed, "/*") {
      inBlockComment = true
      continue
    }
    if m := defineLineRe.FindStringSubmatch(trimmed); m != nil {
      if strings.HasSuffix(trimmed, "\\") {
        return nil, false
      }
      macros[m[1]] = "define:" + strings.TrimSpace(m[2])
      continue
    }
    if m := undefLineRe.FindStringSubmatch(trimmed); m != nil {
      macros[m[1]] = "undef"
      continue
    }
    return nil, false
  }

  if inBlockComment {
    return nil, false
  }
  return macros, true
}

func compileWordSetRegex(words []string) *regexp.Regexp {
  if len(words) == 0 {
    return nil
  }
  quoted := make([]string, 0, len(words))
  for _, w := range words {
    quoted = append(quoted, regexp.QuoteMeta(w))
  }
  return regexp.MustCompile(`\b(?:` + strings.Join(quoted, "|") + `)\b`)
}

type changedBatFile struct {
  relDir     string
  relSlash   string
  content    string
  contentLow string
}

var (
  foreignTypesArgRe = regexp.MustCompile(`(?i)"?--foreign-types=([^"\s]+)"?`)
  fbuildDummyOutRe  = regexp.MustCompile(`(?i)cc-[0-9a-f]+\.fbuild-cc-out`)
)

func collectChangedBatchFiles(curBuildDir string, changedGenRel map[string]bool) []changedBatFile {
  hasBat := false
  for relLow := range changedGenRel {
    if strings.HasSuffix(relLow, ".bat") || strings.HasSuffix(relLow, ".cmd") {
      hasBat = true
      break
    }
  }
  if !hasBat {
    return nil
  }

  absCur, err := filepath.Abs(curBuildDir)
  if err != nil {
    return nil
  }

  var files []changedBatFile
  _ = filepath.WalkDir(absCur, func(walkPath string, d os.DirEntry, walkErr error) error {
    if walkErr != nil {
      return nil
    }
    name := d.Name()
    if d.IsDir() {
      if name == "CMakeFiles" || name == "CMakeScratch" || name == "CMakeTmp" || strings.HasSuffix(name, "_autogen") {
        return filepath.SkipDir
      }
      return nil
    }
    lowName := strings.ToLower(name)
    if !strings.HasSuffix(lowName, ".bat") && !strings.HasSuffix(lowName, ".cmd") {
      return nil
    }
    rel, err := filepath.Rel(absCur, walkPath)
    if err != nil {
      return nil
    }
    relSlash := filepath.ToSlash(rel)
    if !changedGenRel[strings.ToLower(relSlash)] {
      return nil
    }
    raw, err := os.ReadFile(walkPath)
    if err != nil {
      return nil
    }
    text := strings.ReplaceAll(string(raw), "\r\n", "\n")
    files = append(files, changedBatFile{
      relDir:     filepath.Dir(rel),
      relSlash:   relSlash,
      content:    text,
      contentLow: strings.ToLower(text),
    })
    return nil
  })
  return files
}

func isEquivalentBatchInPrev(
  curBat changedBatFile,
  targetBaseLow string,
  prevBuildDir string,
  prevGenFile string,
  prevBatCache map[string][]changedBatFile,
) (bool, string) {
  dirKey := strings.ToLower(filepath.ToSlash(curBat.relDir))
  prevBats, loaded := prevBatCache[dirKey]
  if !loaded {
    prevDir := filepath.Join(prevBuildDir, curBat.relDir)
    entries, err := os.ReadDir(prevDir)
    if err == nil {
      for _, ent := range entries {
        if ent.IsDir() {
          continue
        }
        lowName := strings.ToLower(ent.Name())
        if !strings.HasSuffix(lowName, ".bat") && !strings.HasSuffix(lowName, ".cmd") {
          continue
        }
        raw, err := os.ReadFile(filepath.Join(prevDir, ent.Name()))
        if err != nil {
          continue
        }
        text := strings.ReplaceAll(string(raw), "\r\n", "\n")
        prevBats = append(prevBats, changedBatFile{
          relDir:     curBat.relDir,
          relSlash:   filepath.ToSlash(filepath.Join(curBat.relDir, ent.Name())),
          content:    text,
          contentLow: strings.ToLower(text),
        })
      }
    }
    prevBatCache[dirKey] = prevBats
  }

  lastDiag := fmt.Sprintf("noPrevMatch(prevCount=%d,relDir=%s)", len(prevBats), curBat.relDir)
  for _, prevBat := range prevBats {
    if !strings.Contains(prevBat.contentLow, targetBaseLow) {
      continue
    }
    eq, diag := batchScriptsEquivalentIgnoringForeignTypes(curBat.content, prevBat.content, prevGenFile)
    if eq {
      return true, ""
    }
    lastDiag = "vs " + prevBat.relSlash + ": " + diag
  }
  return false, lastDiag
}

func batchScriptsEquivalentIgnoringForeignTypes(curText string, prevText string, prevGenFile string) (bool, string) {
  if strings.TrimSpace(curText) == strings.TrimSpace(prevText) {
    return true, ""
  }

  normalizeBat := func(s string) string {
    s = foreignTypesArgRe.ReplaceAllString(s, "--foreign-types=<REDACTED>")
    s = fbuildDummyOutRe.ReplaceAllString(s, "cc-<HASH>.fbuild-cc-out")
    return strings.TrimSpace(s)
  }
  curNorm := normalizeBat(curText)
  prevNorm := normalizeBat(prevText)
  if curNorm != prevNorm {
    return false, firstDiffSnippet(curNorm, prevNorm)
  }

  // Extract foreign-type JSON lists and verify none of the differing modules are referenced
  // in the generated registration source file from the previous build.
  curForeign := extractForeignTypeSet(curText)
  prevForeign := extractForeignTypeSet(prevText)
  var diffStems []string
  for item := range curForeign {
    if !prevForeign[item] {
      diffStems = append(diffStems, foreignMetaStem(item))
    }
  }
  for item := range prevForeign {
    if !curForeign[item] {
      diffStems = append(diffStems, foreignMetaStem(item))
    }
  }
  if len(diffStems) == 0 {
    return true, ""
  }

  prevGenBytes, err := os.ReadFile(prevGenFile)
  if err != nil {
    return false, "readPrevGenErr"
  }
  prevGenLow := strings.ToLower(string(prevGenBytes))
  for _, stem := range diffStems {
    if stem == "" {
      return false, "emptyStem"
    }
    if strings.Contains(prevGenLow, stem) {
      return false, "stemReferenced=" + stem
    }
  }
  return true, ""
}

func firstDiffSnippet(a string, b string) string {
  minLen := len(a)
  if len(b) < minLen {
    minLen = len(b)
  }
  diffPos := minLen
  for i := 0; i < minLen; i++ {
    if a[i] != b[i] {
      diffPos = i
      break
    }
  }
  start := diffPos - 40
  if start < 0 {
    start = 0
  }
  clip := func(s string) string {
    if start >= len(s) {
      return ""
    }
    end := start + 160
    if end > len(s) {
      end = len(s)
    }
    return strings.ReplaceAll(s[start:end], "\n", "\\n")
  }
  return fmt.Sprintf("normDiff@%d cur=%q prev=%q", diffPos, clip(a), clip(b))
}

func extractForeignTypeSet(batText string) map[string]bool {
  out := make(map[string]bool)
  for _, m := range foreignTypesArgRe.FindAllStringSubmatch(batText, -1) {
    parts := strings.FieldsFunc(m[1], func(r rune) bool {
      return r == ',' || r == ';'
    })
    for _, item := range parts {
      cleaned := strings.ToLower(strings.TrimSpace(strings.Trim(item, "\"'")))
      if cleaned != "" {
        out[cleaned] = true
      }
    }
  }
  return out
}

func foreignMetaStem(metaPath string) string {
  base := strings.ToLower(pathBase(metaPath))
  for _, suffix := range []string{
    "_relwithdebinfo_metatypes.json",
    "_release_metatypes.json",
    "_debug_metatypes.json",
    "_minsizerel_metatypes.json",
    "_metatypes.json",
    ".json",
  } {
    if strings.HasSuffix(base, suffix) {
      base = strings.TrimSuffix(base, suffix)
      break
    }
  }
  base = strings.TrimPrefix(base, "qt6")
  return base
}

func execArgsReferenceChangedFile(args string, curBuildDir string, changedGenRel map[string]bool) bool {
  if args == "" || len(changedGenRel) == 0 {
    return false
  }
  for _, tok := range strings.Fields(args) {
    cleaned := strings.Trim(tok, "\"'")
    if cleaned == "" {
      continue
    }
    diskPath := resolveBuildOrRepoPath(cleaned, curBuildDir)
    if rel, ok := relUnderDir(diskPath, curBuildDir); ok {
      if changedGenRel[strings.ToLower(rel)] {
        return true
      }
    }
  }
  return false
}

func isHeaderExt(ext string) bool {
  switch ext {
  case ".h", ".hpp", ".hh", ".hxx", ".inl", ".inc":
    return true
  default:
    return false
  }
}

func computeTaintedHeaders(
  seedWholeBases map[string]bool,
  macroOnlyHeaderPaths map[string]bool,
  changedMacroRe *regexp.Regexp,
  repoRoot string,
  curBuildDir string,
  prevBuildDir string,
) (map[string]bool, error) {
  tainted := make(map[string]bool, len(seedWholeBases))
  for b := range seedWholeBases {
    tainted[b] = true
  }
  if len(tainted) == 0 && changedMacroRe == nil {
    return tainted, nil
  }

  absPrev, _ := filepath.Abs(prevBuildDir)
  normAbsPrev := ""
  if absPrev != "" {
    normAbsPrev = path.Clean(strings.ReplaceAll(absPrev, "\\", "/"))
  }

  reverseIncludes := make(map[string][]string)
  roots := []string{}
  if repoRoot != "" {
    for _, sub := range []string{"src", "muse", "thirdparty", "muse_deps"} {
      cand := filepath.Join(repoRoot, sub)
      if st, err := os.Stat(cand); err == nil && st.IsDir() {
        roots = append(roots, cand)
      }
    }
    if len(roots) == 0 {
      roots = append(roots, repoRoot)
    }
  }
  if curBuildDir != "" {
    roots = append(roots, curBuildDir)
  }

  for _, root := range roots {
    _ = filepath.WalkDir(root, func(walkPath string, d os.DirEntry, walkErr error) error {
      if walkErr != nil {
        return nil
      }
      name := d.Name()
      if d.IsDir() {
        if normAbsPrev != "" {
          normWalk := path.Clean(strings.ReplaceAll(walkPath, "\\", "/"))
          if strings.EqualFold(normWalk, normAbsPrev) {
            return filepath.SkipDir
          }
        }
        if name == ".git" || name == "CMakeFiles" || name == "dev-docs" || strings.HasPrefix(name, "build.release.") {
          return filepath.SkipDir
        }
        return nil
      }
      if !isHeaderExt(strings.ToLower(filepath.Ext(name))) {
        return nil
      }
      // Do not taint the macro-only config headers themselves; only taint headers that reference a changed macro.
      absWalk, _ := filepath.Abs(walkPath)
      if macroOnlyHeaderPaths[normObjKey(absWalk)] || macroOnlyHeaderPaths[normObjKey(walkPath)] {
        return nil
      }

      selfBase := strings.ToLower(name)
      incBases, mentionsMacro := scanHeaderIncludesAndMacros(walkPath, changedMacroRe)
      for _, incBase := range incBases {
        reverseIncludes[incBase] = append(reverseIncludes[incBase], selfBase)
      }
      if mentionsMacro {
        tainted[selfBase] = true
      }
      return nil
    })
  }

  queue := make([]string, 0, len(tainted))
  for b := range tainted {
    queue = append(queue, b)
  }
  for len(queue) > 0 {
    cur := queue[0]
    queue = queue[1:]
    for _, parent := range reverseIncludes[cur] {
      if !tainted[parent] {
        tainted[parent] = true
        queue = append(queue, parent)
      }
    }
  }

  return tainted, nil
}

func markTaintedAutogenTargets(
  curBuildDir string,
  taintedHeaders map[string]bool,
  changedMacroRe *regexp.Regexp,
  taintedAutogenDirs map[string]bool,
) {
  if len(taintedHeaders) == 0 && changedMacroRe == nil {
    return
  }
  absCur, err := filepath.Abs(curBuildDir)
  if err != nil {
    return
  }
  _ = filepath.WalkDir(absCur, func(walkPath string, d os.DirEntry, walkErr error) error {
    if walkErr != nil || d.IsDir() {
      return nil
    }
    if strings.ToLower(d.Name()) != "autogeninfo.json" {
      return nil
    }
    raw, err := os.ReadFile(walkPath)
    if err != nil {
      return nil
    }
    var info autogenInfoJSON
    if err := json.Unmarshal(raw, &info); err != nil {
      return nil
    }
    isTainted := false
    for _, entry := range info.Headers {
      if len(entry) == 0 {
        continue
      }
      hPath := entry[0]
      if taintedHeaders[strings.ToLower(pathBase(hPath))] || fileIncludesHeaderOrMentionsMacro(hPath, taintedHeaders, changedMacroRe) {
        isTainted = true
        break
      }
    }
    if !isTainted {
      for _, entry := range info.Sources {
        if len(entry) == 0 {
          continue
        }
        if fileIncludesHeaderOrMentionsMacro(entry[0], taintedHeaders, changedMacroRe) {
          isTainted = true
          break
        }
      }
    }
    if isTainted {
      parentName := strings.ToLower(filepath.Base(filepath.Dir(walkPath)))
      if strings.HasSuffix(parentName, "_autogen.dir") {
        taintedAutogenDirs[strings.TrimSuffix(parentName, ".dir")+"/"] = true
      }
    }
    return nil
  })
}

func scanHeaderIncludesAndMacros(filePath string, changedMacroRe *regexp.Regexp) ([]string, bool) {
  fh, err := os.Open(filePath)
  if err != nil {
    return nil, false
  }
  defer fh.Close()

  var bases []string
  mentionsMacro := false
  scanner := bufio.NewScanner(fh)
  buf := make([]byte, 0, 64*1024)
  scanner.Buffer(buf, 1024*1024)
  for scanner.Scan() {
    line := scanner.Text()
    if strings.Contains(line, "include") {
      if m := includeLineRe.FindStringSubmatch(line); m != nil {
        bases = append(bases, strings.ToLower(pathBase(m[1])))
      }
    }
    if !mentionsMacro && changedMacroRe != nil && changedMacroRe.MatchString(line) {
      mentionsMacro = true
    }
  }
  return bases, mentionsMacro
}

func fileIncludesHeaderOrMentionsMacro(
  filePath string,
  taintedHeaders map[string]bool,
  changedMacroRe *regexp.Regexp,
) bool {
  if len(taintedHeaders) == 0 && changedMacroRe == nil {
    return false
  }
  fh, err := os.Open(filePath)
  if err != nil {
    return false
  }
  defer fh.Close()

  scanner := bufio.NewScanner(fh)
  buf := make([]byte, 0, 64*1024)
  scanner.Buffer(buf, 1024*1024)
  for scanner.Scan() {
    line := scanner.Text()
    if len(taintedHeaders) > 0 && strings.Contains(line, "include") {
      if m := includeLineRe.FindStringSubmatch(line); m != nil {
        if taintedHeaders[strings.ToLower(pathBase(m[1]))] {
          return true
        }
      }
    }
    if changedMacroRe != nil && changedMacroRe.MatchString(line) {
      return true
    }
  }
  return false
}

func resolveBuildOrRepoPath(p string, buildDir string) string {
  pSlash := strings.ReplaceAll(p, "\\", "/")
  if filepath.IsAbs(p) || isWindowsAbs(p) {
    return filepath.FromSlash(path.Clean(pSlash))
  }
  bSlash := strings.TrimRight(strings.ReplaceAll(buildDir, "\\", "/"), "/")
  if bSlash == "" {
    return filepath.FromSlash(path.Clean(pSlash))
  }
  return filepath.FromSlash(path.Clean(bSlash + "/" + pSlash))
}

func relUnderDir(targetPath string, dir string) (string, bool) {
  normDir := path.Clean(strings.ReplaceAll(dir, "\\", "/"))
  normPath := path.Clean(strings.ReplaceAll(targetPath, "\\", "/"))
  if absD, err := filepath.Abs(dir); err == nil {
    normDir = path.Clean(strings.ReplaceAll(absD, "\\", "/"))
  }
  if !isWindowsAbs(normPath) && !filepath.IsAbs(normPath) {
    if absP, err := filepath.Abs(targetPath); err == nil {
      normPath = path.Clean(strings.ReplaceAll(absP, "\\", "/"))
    }
  }
  normDir = strings.TrimRight(normDir, "/")
  prefix := normDir + "/"
  if len(normPath) > len(prefix) && strings.EqualFold(normPath[:len(prefix)], prefix) {
    return normPath[len(prefix):], true
  }
  return "", false
}

func mapBuildOutputPath(bffOutPath string, curBuildDir string, prevBuildDir string) (string, string, bool) {
  cleaned := path.Clean(strings.ReplaceAll(bffOutPath, "\\", "/"))
  if !filepath.IsAbs(cleaned) && !isWindowsAbs(cleaned) {
    rel := filepath.FromSlash(cleaned)
    return filepath.Join(prevBuildDir, rel), filepath.Join(curBuildDir, rel), true
  }
  if rel, ok := relUnderDir(cleaned, curBuildDir); ok {
    relOS := filepath.FromSlash(rel)
    return filepath.Join(prevBuildDir, relOS), filepath.Join(curBuildDir, relOS), true
  }
  return "", "", false
}

func isRegularFile(filePath string) bool {
  st, err := os.Stat(filePath)
  return err == nil && !st.IsDir()
}

func filesEqualBytes(pathA string, pathB string) bool {
  a, errA := os.ReadFile(pathA)
  if errA != nil {
    return false
  }
  b, errB := os.ReadFile(pathB)
  if errB != nil {
    return false
  }
  return bytes.Equal(a, b)
}

func linkOrCopyFile(src string, dst string) error {
  if err := os.MkdirAll(filepath.Dir(dst), 0755); err != nil {
    return err
  }
  _ = os.Remove(dst)
  if err := os.Link(src, dst); err == nil {
    return nil
  }
  in, err := os.Open(src)
  if err != nil {
    return err
  }
  defer in.Close()
  out, err := os.Create(dst)
  if err != nil {
    return err
  }
  if _, err := io.Copy(out, in); err != nil {
    _ = out.Close()
    return err
  }
  return out.Close()
}
