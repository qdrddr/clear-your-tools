package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func writeFiles(t *testing.T, dir string, names ...string) {
	t.Helper()
	for _, name := range names {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(name), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

func TestShellEnvLinesExportSearchPathNotArchive(t *testing.T) {
	dest := filepath.Join(t.TempDir(), "cache dir", "x86_64-unknown-linux-gnu")
	for _, shell := range []string{shellSh, shellPowerShell, shellCmd} {
		lines := shellEnvLines(dest, shell)
		if len(lines) != 2 {
			t.Fatalf("%s: got %d lines: %v", shell, len(lines), lines)
		}
		joined := strings.Join(lines, "\n")
		if !strings.Contains(joined, "-L"+dest) || !strings.Contains(joined, "-I"+dest) {
			t.Fatalf("%s: missing -L/-I %s in %q", shell, dest, joined)
		}
		if strings.Contains(joined, "libcyt_indexer.a") || strings.Contains(joined, ".lib") {
			t.Fatalf("%s: archive path must not be exported: %q", shell, joined)
		}
	}
	if got := shellEnvLines("/c", shellSh)[1]; got != "export CGO_LDFLAGS='-L/c'" {
		t.Fatalf("sh line = %q", got)
	}
	if got := shellEnvLines(`C:\c`, shellPowerShell)[1]; got != `$env:CGO_LDFLAGS = '-LC:\c'` {
		t.Fatalf("powershell line = %q", got)
	}
	if got := shellEnvLines(`C:\c`, shellCmd)[1]; got != `set "CGO_LDFLAGS=-LC:\c"` {
		t.Fatalf("cmd line = %q", got)
	}
}

func TestCgoFlagFieldQuotesPathsWithSpaces(t *testing.T) {
	cases := map[string]string{
		"-L/plain":          "-L/plain",
		`-LC:\Users\A B\c`:  `"-LC:\Users\A B\c"`,
		`-L/odd "quote" d`:  `'-L/odd "quote" d'`,
		"-L/tab\there/dest": "\"-L/tab\there/dest\"",
	}
	for in, want := range cases {
		if got := cgoFlagField(in); got != want {
			t.Fatalf("cgoFlagField(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestResolveShell(t *testing.T) {
	env := func(vars map[string]string) func(string) string {
		return func(key string) string { return vars[key] }
	}
	cases := []struct {
		flag, goos string
		vars       map[string]string
		want       string
	}{
		{"", "windows", nil, shellPowerShell},
		{"auto", "windows", map[string]string{"MSYSTEM": "MINGW64"}, shellSh},
		{"", "windows", map[string]string{"SHELL": "/usr/bin/bash"}, shellSh},
		{"", "linux", nil, shellSh},
		{"", "darwin", nil, shellSh},
		{"pwsh", "linux", nil, shellPowerShell},
		{"CMD", "windows", nil, shellCmd},
		{"zsh", "windows", nil, shellSh},
	}
	for _, tc := range cases {
		got, err := resolveShell(tc.flag, tc.goos, env(tc.vars))
		if err != nil || got != tc.want {
			t.Fatalf("resolveShell(%q, %q) = %q, %v; want %q", tc.flag, tc.goos, got, err, tc.want)
		}
	}
	if _, err := resolveShell("fish", "linux", env(nil)); err == nil {
		t.Fatal("expected error for unsupported shell")
	}
	if !strings.Contains(printEnvHint(shellPowerShell), "Invoke-Expression") {
		t.Fatal("powershell hint must not use eval")
	}
}

func TestResolveStaticOnlyDefaults(t *testing.T) {
	for _, triplet := range []string{"x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu", "x86_64-apple-darwin", "aarch64-apple-darwin"} {
		if got, _ := resolveStaticOnly(triplet, false, false); !got {
			t.Fatalf("%s: static-only must be the default", triplet)
		}
		if got, _ := resolveStaticOnly(triplet, false, true); got {
			t.Fatalf("%s: -shared must keep the shared library", triplet)
		}
	}
	for _, triplet := range []string{"x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc"} {
		if got, _ := resolveStaticOnly(triplet, false, false); got {
			t.Fatalf("%s: Windows needs the DLL by default", triplet)
		}
	}
	if _, err := resolveStaticOnly("x86_64-unknown-linux-gnu", true, true); err == nil {
		t.Fatal("expected error for -static-only with -shared")
	}
}

func TestResolveStaticOnlyRejectedOnWindows(t *testing.T) {
	for _, triplet := range []string{"x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc"} {
		_, err := resolveStaticOnly(triplet, true, false)
		if err == nil {
			t.Fatalf("%s: -static-only must be rejected", triplet)
		}
		for _, want := range []string{"libcyt_indexer.a", "cyt_indexer.dll", "import library"} {
			if !strings.Contains(err.Error(), want) {
				t.Fatalf("%s: error %q should mention %q", triplet, err, want)
			}
		}
		if got, err := resolveStaticOnly(triplet, false, true); err != nil || got {
			t.Fatalf("%s: -shared = %v, %v", triplet, got, err)
		}
	}
	for _, triplet := range []string{"x86_64-unknown-linux-gnu", "aarch64-apple-darwin"} {
		if got, err := resolveStaticOnly(triplet, true, false); err != nil || !got {
			t.Fatalf("%s: -static-only = %v, %v", triplet, got, err)
		}
	}
}

func TestEnsureNativeStaticOnlyWindowsKeepsLayout(t *testing.T) {
	t.Setenv("CYT_REPO_ROOT", "")
	t.Setenv("GITHUB_WORKSPACE", "")
	triplet := "x86_64-pc-windows-msvc"
	cacheRoot := t.TempDir()
	nativeDir := t.TempDir()
	cacheDest := filepath.Join(cacheRoot, "9.9.9", triplet)
	if err := os.MkdirAll(cacheDest, 0o755); err != nil {
		t.Fatal(err)
	}
	writeFiles(t, cacheDest, "cyt_indexer.dll", "cyt_indexer.dll.lib", "libcyt_indexer.a", "cyt_indexer.h")

	_, _, err := ensureNative(ensureConfig{
		version: "9.9.9", repo: defaultRepo, triplet: triplet,
		cacheRoot: cacheRoot, nativeDir: nativeDir, staticOnly: true,
	})
	if err == nil {
		t.Fatal("ensureNative must refuse static-only on Windows")
	}
	if !fileExists(filepath.Join(cacheDest, "cyt_indexer.dll")) {
		t.Fatal("refused run must not prune the cached DLL")
	}
	if fileExists(filepath.Join(nativeDir, "libcyt_indexer.a")) {
		t.Fatal("refused run must not install a DLL-less layout")
	}
}

func TestEnsureNativeDefaultOmitsSharedLibOnUnix(t *testing.T) {
	t.Setenv("CYT_REPO_ROOT", "")
	t.Setenv("GITHUB_WORKSPACE", "")
	cases := map[string]string{
		"x86_64-unknown-linux-gnu": "libcyt_indexer.so",
		"aarch64-apple-darwin":     "libcyt_indexer.dylib",
	}
	for triplet, shared := range cases {
		cacheRoot := t.TempDir()
		nativeDir := t.TempDir()
		cacheDest := filepath.Join(cacheRoot, "9.9.9", triplet)
		if err := os.MkdirAll(cacheDest, 0o755); err != nil {
			t.Fatal(err)
		}
		writeFiles(t, cacheDest, "libcyt_indexer.a", shared, "cyt_indexer.h")
		staticOnly, err := resolveStaticOnly(triplet, false, false)
		if err != nil {
			t.Fatal(err)
		}
		dest, installed, err := ensureNative(ensureConfig{
			version: "9.9.9", repo: defaultRepo, triplet: triplet,
			cacheRoot: cacheRoot, nativeDir: nativeDir, staticOnly: staticOnly,
		})
		if err != nil || !installed || dest != cacheDest {
			t.Fatalf("%s: ensureNative = %q, %v, %v", triplet, dest, installed, err)
		}
		for _, dir := range []string{cacheDest, nativeDir} {
			if fileExists(filepath.Join(dir, shared)) {
				t.Fatalf("%s: %s left in %s; the linker would prefer it", triplet, shared, dir)
			}
			if !fileExists(filepath.Join(dir, "libcyt_indexer.a")) {
				t.Fatalf("%s: static archive missing in %s", triplet, dir)
			}
		}
	}
}

func TestNeedsDownloadAfterStaticOnlyPrune(t *testing.T) {
	dir := t.TempDir()
	triplet := "x86_64-unknown-linux-gnu"
	writeFiles(t, dir, "libcyt_indexer.a")
	if needsDownload(ensureConfig{triplet: triplet, staticOnly: true}, dir, false) {
		t.Fatal("static-only run must reuse the cached archive")
	}
	if !needsDownload(ensureConfig{triplet: triplet}, dir, false) {
		t.Fatal("-shared run must restore the pruned shared library")
	}
	if needsDownload(ensureConfig{triplet: triplet}, dir, true) {
		t.Fatal("monorepo artifacts must not trigger a download")
	}
}

func TestArtifactNamesWindowsUseMinGWImportLib(t *testing.T) {
	for _, triplet := range []string{"x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc"} {
		names := artifactNames(triplet, false)
		for _, want := range []string{"libcyt_indexer.a", "cyt_indexer.dll", "cyt_indexer.dll.lib", "cyt_indexer.h"} {
			if !slices.Contains(names, want) {
				t.Fatalf("%s: %s missing from %v", triplet, want, names)
			}
		}
		if slices.Contains(names, "cyt_indexer.lib") {
			t.Fatalf("%s: MSVC static library must not be installed for cgo: %v", triplet, names)
		}
	}
	if names := artifactNames("x86_64-unknown-linux-gnu", true); !slices.Equal(names, []string{"cyt_indexer.h", "libcyt_indexer.a"}) {
		t.Fatalf("linux static-only names = %v", names)
	}
}

func TestCopyArtifactsWindowsDropsMSVCStaticLib(t *testing.T) {
	src := t.TempDir()
	dest := t.TempDir()
	triplet := "x86_64-pc-windows-msvc"
	writeFiles(t, src, "cyt_indexer.dll", "cyt_indexer.dll.lib", "cyt_indexer.lib", "libcyt_indexer.a", "cyt_indexer.h")
	writeFiles(t, dest, "cyt_indexer.lib") // left by an older install
	if err := copyArtifacts(src, dest, triplet, false); err != nil {
		t.Fatal(err)
	}
	if fileExists(filepath.Join(dest, "cyt_indexer.lib")) {
		t.Fatal("cyt_indexer.lib must not stay in the cgo -L directory")
	}
	for _, name := range []string{"libcyt_indexer.a", "cyt_indexer.dll", "cyt_indexer.dll.lib"} {
		if !fileExists(filepath.Join(dest, name)) {
			t.Fatalf("%s missing", name)
		}
	}
}

func TestCopyFilePreservesModTime(t *testing.T) {
	src := filepath.Join(t.TempDir(), "a")
	dest := filepath.Join(t.TempDir(), "a")
	writeFiles(t, filepath.Dir(src), "a")
	old := time.Now().Add(-48 * time.Hour).Truncate(time.Second)
	if err := os.Chtimes(src, old, old); err != nil {
		t.Fatal(err)
	}
	if err := copyFile(src, dest); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(dest)
	if err != nil {
		t.Fatal(err)
	}
	if !info.ModTime().Equal(old) {
		t.Fatalf("mod time = %v, want %v", info.ModTime(), old)
	}
}

func TestHasNativeLibsMinGWImportLib(t *testing.T) {
	dir := t.TempDir()
	writeFiles(t, dir, "libcyt_indexer.a")
	if !hasNativeLibs(dir, "aarch64-pc-windows-msvc") {
		t.Fatal("libcyt_indexer.a must satisfy hasNativeLibs on Windows")
	}
}

func TestVerifyArchiveWithPin(t *testing.T) {
	data := []byte("archive bytes")
	sum := sha256.Sum256(data)
	good := hex.EncodeToString(sum[:])
	const archive = "cyt-indexer-ffi-x86_64-unknown-linux-gnu.tar.gz"
	sums := []byte(good + "  " + archive + "\n")
	if err := verifyArchive(data, archive, sums, ""); err != nil {
		t.Fatalf("unpinned: %v", err)
	}
	if err := verifyArchive(data, archive, sums, good); err != nil {
		t.Fatalf("pinned: %v", err)
	}
	// Archive and SHA256SUMS replaced together still fail against the pin.
	forged := []byte("forged bytes")
	forgedSum := sha256.Sum256(forged)
	forgedSums := []byte(hex.EncodeToString(forgedSum[:]) + "  " + archive + "\n")
	if err := verifyArchive(forged, archive, forgedSums, ""); err != nil {
		t.Fatalf("consistent forged release passes SHA256SUMS: %v", err)
	}
	if err := verifyArchive(forged, archive, forgedSums, good); err == nil {
		t.Fatal("pinned hash must reject a replaced archive")
	}
	if err := verifyArchive(data, archive, []byte(strings.Repeat("0", 64)+"  "+archive+"\n"), good); err == nil {
		t.Fatal("SHA256SUMS mismatch must still fail")
	}
}

func TestResolveSHA256Pin(t *testing.T) {
	upper := strings.Repeat("AB", 32)
	t.Setenv("CYT_NATIVE_SHA256", "")
	if got, err := resolveSHA256Pin(""); err != nil || got != "" {
		t.Fatalf("empty pin = %q, %v", got, err)
	}
	if got, err := resolveSHA256Pin(" " + upper + " "); err != nil || got != strings.ToLower(upper) {
		t.Fatalf("flag pin = %q, %v", got, err)
	}
	t.Setenv("CYT_NATIVE_SHA256", upper)
	if got, err := resolveSHA256Pin(""); err != nil || got != strings.ToLower(upper) {
		t.Fatalf("env pin = %q, %v", got, err)
	}
	if _, err := resolveSHA256Pin("deadbeef"); err == nil {
		t.Fatal("short pin must be rejected")
	}
}

func TestModuleDefinitionMarksData(t *testing.T) {
	got := string(moduleDefinition("cyt_indexer.dll", []peExport{{name: "cyt_get_version"}, {name: "CYT_TABLE", data: true}}))
	want := "LIBRARY \"cyt_indexer.dll\"\nEXPORTS\ncyt_get_version\nCYT_TABLE DATA\n"
	if got != want {
		t.Fatalf("moduleDefinition = %q, want %q", got, want)
	}
}

func TestDlltoolSelectionPerArch(t *testing.T) {
	if got := dlltoolMachine("aarch64-pc-windows-msvc"); got != "arm64" {
		t.Fatalf("arm64 machine = %q", got)
	}
	if got := dlltoolMachine("x86_64-pc-windows-msvc"); got != "i386:x86-64" {
		t.Fatalf("x64 machine = %q", got)
	}
	if got := dlltoolCandidates("aarch64-pc-windows-msvc")[0]; got != "aarch64-w64-mingw32-dlltool" {
		t.Fatalf("arm64 first candidate = %q", got)
	}
}

func TestDlltoolCommandUsesOnlyFixedNamesInWorkDir(t *testing.T) {
	work := t.TempDir()
	cmd := dlltoolCommand("llvm-dlltool", "aarch64-pc-windows-msvc", work)
	want := []string{
		"llvm-dlltool", "-m", "arm64", "-d", "cyt_indexer.def",
		"-D", "cyt_indexer.dll", "-l", "libcyt_indexer.a",
	}
	if strings.Join(cmd.Args, " ") != strings.Join(want, " ") || cmd.Dir != work {
		t.Fatalf("arm64 dlltool = %q in %q", cmd.Args, cmd.Dir)
	}
	if got := dlltoolCommand("dlltool", "x86_64-pc-windows-msvc", work).Args[2]; got != "i386:x86-64" {
		t.Fatalf("x64 machine = %q", got)
	}
	if mingwImportLibFile != mingwImportLibName("x86_64-pc-windows-msvc") ||
		mingwDLLName != sharedLibName("x86_64-pc-windows-msvc") {
		t.Fatal("fixed dlltool names drifted from the installed library names")
	}
}

func TestEnsureMinGWImportLibWithoutDLLIsNoop(t *testing.T) {
	dir := t.TempDir()
	if err := ensureMinGWImportLib(dir, "x86_64-pc-windows-msvc"); err != nil {
		t.Fatal(err)
	}
	if fileExists(filepath.Join(dir, "libcyt_indexer.a")) {
		t.Fatal("no import library can be made without the DLL")
	}
}

func TestEnsureMinGWImportLibKeepsFreshLib(t *testing.T) {
	dir := t.TempDir()
	writeFiles(t, dir, "cyt_indexer.dll", "libcyt_indexer.a")
	past := time.Now().Add(-time.Hour)
	if err := os.Chtimes(filepath.Join(dir, "cyt_indexer.dll"), past, past); err != nil {
		t.Fatal(err)
	}
	// The fake DLL is not a PE image, so any regeneration attempt would fail.
	if err := ensureMinGWImportLib(dir, "x86_64-pc-windows-msvc"); err != nil {
		t.Fatalf("fresh import library must be reused: %v", err)
	}
	if err := os.Chtimes(filepath.Join(dir, "libcyt_indexer.a"), past.Add(-time.Hour), past.Add(-time.Hour)); err != nil {
		t.Fatal(err)
	}
	if err := ensureMinGWImportLib(dir, "x86_64-pc-windows-msvc"); err == nil {
		t.Fatal("an import library older than the DLL must be regenerated")
	}
}

// TestEnsureMinGWImportLibFromBuiltDLL runs against a real FFI DLL when one is
// available (CYT_TEST_FFI_DLL, or the monorepo debug/release build) and dlltool
// is on PATH; the archive dlltool writes must name every export.
func TestEnsureMinGWImportLibFromBuiltDLL(t *testing.T) {
	triplet := "x86_64-pc-windows-msvc"
	dll := os.Getenv("CYT_TEST_FFI_DLL")
	if dll == "" {
		root := repoRootFromCwd()
		for _, profile := range []string{"debug", "release"} {
			candidate := filepath.Join(root, "target", triplet, profile, "cyt_indexer.dll")
			if root != "" && fileExists(candidate) {
				dll = candidate
				break
			}
		}
	}
	if dll == "" {
		t.Skip("no cyt_indexer.dll built")
	}
	exports, err := readPEExports(dll)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.ContainsFunc(exports, func(e peExport) bool { return e.name == "cyt_get_version" && !e.data }) {
		t.Skipf("%s is not an ffi build (%d exports)", dll, len(exports))
	}
	if _, err := findDlltool(triplet); err != nil {
		t.Skip(err)
	}
	dir := t.TempDir()
	if err := copyFile(dll, filepath.Join(dir, "cyt_indexer.dll")); err != nil {
		t.Fatal(err)
	}
	if err := ensureMinGWImportLib(dir, triplet); err != nil {
		t.Fatal(err)
	}
	lib, err := os.ReadFile(filepath.Join(dir, "libcyt_indexer.a"))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(lib, []byte("!<arch>\n")) || !bytes.Contains(lib, []byte("cyt_get_version")) {
		t.Fatal("generated import library is not an archive naming cyt_get_version")
	}
	if nm, err := exec.LookPath("llvm-nm"); err == nil {
		out, err := exec.Command(nm, filepath.Join(dir, "libcyt_indexer.a")).CombinedOutput()
		if err != nil || !bytes.Contains(out, []byte("__imp_cyt_get_version")) {
			t.Fatalf("llvm-nm: %v\n%s", err, out)
		}
	}
}
