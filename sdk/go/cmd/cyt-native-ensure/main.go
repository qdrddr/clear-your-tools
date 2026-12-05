// Command cyt-native-ensure downloads or copies cyt-indexer C FFI artifacts for the host platform.
package main

import (
	"archive/tar"
	"bufio"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/qdrddr/clear-your-tools/sdk/go/v2/moduleversion"
)

const (
	dirPerm            = 0o750
	filePerm           = 0o644
	maxExtractFileSize = 512 * 1024 * 1024
	httpTimeout        = 10 * time.Minute
)

var (
	repoPattern   = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	assetPattern  = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	tagPattern    = regexp.MustCompile(`^v[0-9]+\.[0-9]+\.[0-9]+$`)
	sha256Pattern = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
)

func main() {
	var (
		version    = flag.String("version", "", "Release semver (default: CYT_RELEASE_VERSION, then module version)")
		repo       = flag.String("repo", defaultRepo, "GitHub owner/repo for release downloads")
		printEnv   = flag.Bool("print-env", false, "Print shell commands that set CGO_LDFLAGS/CGO_CFLAGS")
		shell      = flag.String("shell", shellAuto, "Syntax for -print-env: sh, powershell, cmd (default: detect)")
		cacheDir   = flag.String("cache-dir", "", "Override cache root (default: XDG_CACHE_HOME/cyt-indexer)")
		nativeDir  = flag.String("native-dir", "", "Also copy artifacts here (default: <sdk/go>/native/<triplet> when writable)")
		staticOnly = flag.Bool("static-only", false, "Install only static library + header (default on Linux and macOS; not supported on Windows)")
		shared     = flag.Bool("shared", false, "Also install the shared library; the linker then prefers it over the static archive")
		sha256Pin  = flag.String("sha256", "", "Expected SHA-256 of the release archive, obtained out of band (default: CYT_NATIVE_SHA256)")
		force      = flag.Bool("force", false, "Re-download even if cached artifacts exist")
	)
	flag.Parse()

	cacheRoot, err := resolveOptionalDir(*cacheDir, "-cache-dir")
	if err != nil {
		fatal(err)
	}
	nativeRoot, err := resolveOptionalDir(*nativeDir, "-native-dir")
	if err != nil {
		fatal(err)
	}

	ver := resolveVersion(*version)
	triplet, err := resolveTriplet()
	if err != nil {
		fatal(err)
	}
	if err := validateTriplet(triplet); err != nil {
		fatal(err)
	}

	wantStaticOnly, err := resolveStaticOnly(triplet, *staticOnly, *shared)
	if err != nil {
		fatal(err)
	}
	pin, err := resolveSHA256Pin(*sha256Pin)
	if err != nil {
		fatal(err)
	}
	envShell, err := resolveShell(*shell, runtime.GOOS, os.Getenv)
	if err != nil {
		fatal(err)
	}

	dest, nativeInstalled, err := ensureNative(ensureConfig{
		version:    ver,
		repo:       *repo,
		triplet:    triplet,
		cacheRoot:  cacheRoot,
		nativeDir:  nativeRoot,
		staticOnly: wantStaticOnly,
		force:      *force,
		sha256:     pin,
	})
	if err != nil {
		fatal(err)
	}
	warnWindowsRuntime(dest, triplet)

	if *printEnv {
		for _, line := range shellEnvLines(dest, envShell) {
			fmt.Println(line)
		}
		return
	}

	fmt.Printf("cyt-indexer native artifacts ready: %s\n", dest)
	fmt.Printf("triplet: %s\n", triplet)
	fmt.Printf("version: %s\n", ver)
	if !nativeInstalled {
		fmt.Fprintf(os.Stderr, "hint: %s before go build\n", printEnvHint(envShell))
	}
}

// resolveStaticOnly decides whether the shared library is left out.
//
// On Linux and macOS the linker prefers libcyt_indexer.so/.dylib over the static
// archive in the same -L directory, and the resulting binary has no rpath to find
// it at run time, so static-only is the default there. Windows links through an
// import library and needs cyt_indexer.dll at run time, so the DLL is kept and
// -static-only is rejected (see checkStaticOnlySupported).
func resolveStaticOnly(triplet string, staticOnly, shared bool) (bool, error) {
	if staticOnly && shared {
		return false, fmt.Errorf("-static-only and -shared are mutually exclusive")
	}
	if err := checkStaticOnlySupported(triplet, staticOnly); err != nil {
		return false, err
	}
	if shared {
		return false, nil
	}
	return staticOnly || !isWindowsMSVC(triplet), nil
}

// checkStaticOnlySupported rejects a static-only install on Windows.
//
// The only static archive in a Windows release is the MSVC cyt_indexer.lib, which
// cgo's MinGW linker cannot use (it needs the MSVC CRT, and Go 1.27+ refuses its
// LLVM bitcode sections). libcyt_indexer.a there is only an import library for
// cyt_indexer.dll, so leaving the DLL out would produce programs that link but
// fail to start.
func checkStaticOnlySupported(triplet string, staticOnly bool) error {
	if !staticOnly || !isWindowsMSVC(triplet) {
		return nil
	}
	return fmt.Errorf(
		"-static-only is not supported for %s: cgo links Windows programs through %s, "+
			"an import library for %s, and no MinGW-compatible static archive exists; "+
			"run without -static-only and ship %s next to the .exe or on PATH",
		triplet, mingwImportLibName(triplet), sharedLibName(triplet), sharedLibName(triplet))
}

func resolveSHA256Pin(flagValue string) (string, error) {
	pin := strings.TrimSpace(flagValue)
	if pin == "" {
		pin = strings.TrimSpace(os.Getenv("CYT_NATIVE_SHA256"))
	}
	if pin == "" {
		return "", nil
	}
	if !sha256Pattern.MatchString(pin) {
		return "", fmt.Errorf("-sha256 must be 64 hex characters, got %q", pin)
	}
	return strings.ToLower(pin), nil
}

// warnWindowsRuntime reports what a Windows cgo build still needs from the user.
func warnWindowsRuntime(dest, triplet string) {
	if !isWindowsMSVC(triplet) {
		return
	}
	if !fileExists(filepath.Join(dest, mingwImportLibName(triplet))) {
		fmt.Fprintf(os.Stderr,
			"warning: %s is missing in %s; cgo (MinGW) cannot link the MSVC libraries. "+
				"Install llvm-mingw or MinGW-w64 so dlltool is on PATH, then rerun with -force\n",
			mingwImportLibName(triplet), dest)
		return
	}
	fmt.Fprintf(os.Stderr,
		"note: programs linked against cyt-indexer need %s next to the .exe or on PATH (%s)\n",
		sharedLibName(triplet), dest)
}

type ensureConfig struct {
	version    string
	repo       string
	triplet    string
	cacheRoot  string
	nativeDir  string
	staticOnly bool
	force      bool
	sha256     string
}

func resolveVersion(flagVersion string) string {
	if flagVersion != "" {
		return strings.TrimPrefix(flagVersion, "v")
	}
	if env := os.Getenv("CYT_RELEASE_VERSION"); env != "" {
		return strings.TrimPrefix(env, "v")
	}
	return moduleversion.Version
}

func ensureNative(cfg ensureConfig) (cacheDest string, nativeInstalled bool, err error) {
	if err := checkStaticOnlySupported(cfg.triplet, cfg.staticOnly); err != nil {
		return "", false, err
	}
	cacheDest, err = cacheDestDir(cfg.cacheRoot, cfg.version, cfg.triplet)
	if err != nil {
		return "", false, err
	}

	monorepoDir := monorepoArtifactDir(cfg.triplet)
	if monorepoDir != "" {
		if err := mkdirAll(cacheDest); err != nil {
			return "", false, err
		}
		// Copy everything: the Windows import library below is derived from the DLL.
		if err := copyArtifacts(monorepoDir, cacheDest, cfg.triplet, false); err != nil {
			return "", false, err
		}
	}

	if needsDownload(cfg, cacheDest, monorepoDir != "") {
		if err := mkdirAll(cacheDest); err != nil {
			return "", false, err
		}
		if err := downloadReleaseArtifacts(cfg.repo, cfg.version, cfg.triplet, cacheDest, cfg.sha256); err != nil {
			return "", false, err
		}
	}
	if isWindowsMSVC(cfg.triplet) {
		if err := ensureMinGWImportLib(cacheDest, cfg.triplet); err != nil {
			fmt.Fprintf(os.Stderr, "warning: could not create %s: %v\n", mingwImportLibName(cfg.triplet), err)
		}
		removeArtifact(cacheDest, staticLibName(cfg.triplet))
	}
	// The cache is what -print-env points the linker at, so it must not keep a
	// shared library that would shadow the static archive.
	if cfg.staticOnly {
		removeSharedLib(cacheDest, cfg.triplet)
	}

	if !hasNativeLibs(cacheDest, cfg.triplet) {
		return "", false, fmt.Errorf("native library not found in %s after ensure", cacheDest)
	}

	nativeDest := cfg.nativeDir
	if nativeDest == "" {
		nativeDest = moduleNativePath(cfg.triplet)
	}
	if nativeDest == "" {
		return cacheDest, false, nil
	}

	if err := copyArtifacts(cacheDest, nativeDest, cfg.triplet, cfg.staticOnly); err != nil {
		return "", false, err
	}
	if !hasNativeLibs(nativeDest, cfg.triplet) {
		return "", false, fmt.Errorf("failed to install native library under %s", nativeDest)
	}
	return cacheDest, true, nil
}

// needsDownload reports whether the cache lacks what this run was asked to install.
func needsDownload(cfg ensureConfig, cacheDest string, fromMonorepo bool) bool {
	if cfg.force || !hasNativeLibs(cacheDest, cfg.triplet) {
		return true
	}
	// An earlier static-only run pruned the shared library from the release cache.
	return !fromMonorepo && !cfg.staticOnly &&
		!fileExists(filepath.Join(cacheDest, sharedLibName(cfg.triplet)))
}

func fileExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

func mkdirAll(dir string) error {
	return os.MkdirAll(dir, dirPerm)
}

func cacheDestDir(cacheRoot, version, triplet string) (string, error) {
	if cacheRoot != "" {
		return filepath.Join(cacheRoot, version, triplet), nil
	}
	if env := os.Getenv("CYT_NATIVE_DIR"); env != "" {
		return filepath.Join(env, version, triplet), nil
	}
	base, err := os.UserCacheDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(base, "cyt-indexer", version, triplet), nil
}

func monorepoArtifactDir(triplet string) string {
	root := repoRootFromCwd()
	if root == "" {
		return ""
	}
	candidate := filepath.Join(root, "target", triplet, "release")
	if hasNativeLibs(candidate, triplet) {
		return candidate
	}
	return ""
}

func repoRootFromCwd() string {
	for _, root := range []string{
		os.Getenv("CYT_REPO_ROOT"),
		os.Getenv("GITHUB_WORKSPACE"),
	} {
		if isRepoRoot(root) {
			return root
		}
	}

	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	for dir := wd; ; dir = filepath.Dir(dir) {
		if isRepoRoot(dir) {
			return dir
		}
		if dir == filepath.Dir(dir) {
			break
		}
	}
	return ""
}

func isRepoRoot(dir string) bool {
	if dir == "" {
		return false
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return false
	}
	defer root.Close()

	if _, err := root.Stat("sdk/go/go.mod"); err != nil {
		return false
	}
	_, err = root.Stat("Cargo.toml")
	return err == nil
}

func hasNativeLibs(dir, triplet string) bool {
	if dir == "" {
		return false
	}
	if _, err := os.Stat(filepath.Join(dir, staticLibName(triplet))); err == nil {
		return true
	}
	for _, name := range []string{mingwImportLibName(triplet), importLibName(triplet)} {
		if name == "" {
			continue
		}
		if _, err := os.Stat(filepath.Join(dir, name)); err == nil {
			return true
		}
	}
	_, err := os.Stat(filepath.Join(dir, sharedLibName(triplet)))
	return err == nil
}

func moduleNativePath(triplet string) string {
	root := sdkModuleRoot()
	if root == "" {
		return ""
	}
	dir := filepath.Join(root, "native", triplet)
	if err := mkdirAll(dir); err != nil {
		return ""
	}
	return dir
}

// artifactNames lists the files installed for cgo.
//
// On Windows the MSVC static library cyt_indexer.lib is left out: cgo's MinGW
// linker cannot use it (it needs the MSVC CRT), GNU ld would fall back to it when
// libcyt_indexer.a is missing, and Go 1.27+ refuses to build when a #cgo -L
// directory holds an archive with LLVM bitcode sections, which it carries.
func artifactNames(triplet string, staticOnly bool) []string {
	names := []string{"cyt_indexer.h"}
	if isWindowsMSVC(triplet) {
		names = append(names, importLibName(triplet), mingwImportLibName(triplet))
	} else {
		names = append(names, staticLibName(triplet))
	}
	if !staticOnly {
		names = append(names, sharedLibName(triplet))
	}
	return names
}

func copyArtifacts(srcDir, destDir, triplet string, staticOnly bool) error {
	if err := checkStaticOnlySupported(triplet, staticOnly); err != nil {
		return err
	}
	if err := mkdirAll(destDir); err != nil {
		return err
	}
	for _, name := range artifactNames(triplet, staticOnly) {
		src := filepath.Join(srcDir, name)
		if _, err := os.Stat(src); err != nil {
			continue
		}
		if err := copyFile(src, filepath.Join(destDir, name)); err != nil {
			return err
		}
	}
	if staticOnly {
		removeSharedLib(destDir, triplet)
	}
	if isWindowsMSVC(triplet) {
		// Left behind by older installs; see artifactNames.
		removeArtifact(destDir, staticLibName(triplet))
	}
	return nil
}

func isPathUnder(path, root string) bool {
	rel, err := filepath.Rel(root, path)
	if err != nil {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

func allowedWritableRoots() ([]string, error) {
	roots := make([]string, 0, 4)
	if cache, err := os.UserCacheDir(); err == nil {
		roots = append(roots, filepath.Clean(cache))
	}
	if home, err := os.UserHomeDir(); err == nil {
		roots = append(roots, filepath.Clean(home))
	}
	if cwd, err := os.Getwd(); err == nil {
		roots = append(roots, filepath.Clean(cwd))
	}
	if root := repoRootFromCwd(); root != "" {
		roots = append(roots, filepath.Clean(root))
	}
	if len(roots) == 0 {
		return nil, fmt.Errorf("could not determine allowed writable roots")
	}
	return roots, nil
}

func resolveOptionalDir(path, purpose string) (string, error) {
	if path == "" {
		return "", nil
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", fmt.Errorf("%s: %w", purpose, err)
	}
	abs = filepath.Clean(abs)
	roots, err := allowedWritableRoots()
	if err != nil {
		return "", err
	}
	for _, root := range roots {
		if isPathUnder(abs, root) {
			return abs, nil
		}
	}
	return "", fmt.Errorf("%s must stay under user cache, home, cwd, or repo root, got %s", purpose, abs)
}

func removeSharedLib(dir, triplet string) {
	removeArtifact(dir, sharedLibName(triplet))
}

func removeArtifact(dir, name string) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return
	}
	defer root.Close()
	_ = root.Remove(name)
}

func copyFile(src, dest string) error {
	srcDir, srcName := filepath.Split(src)
	destDir, destName := filepath.Split(dest)

	srcRoot, err := os.OpenRoot(srcDir)
	if err != nil {
		return err
	}
	defer srcRoot.Close()

	destRoot, err := os.OpenRoot(destDir)
	if err != nil {
		return err
	}
	defer destRoot.Close()

	in, err := srcRoot.Open(srcName)
	if err != nil {
		return err
	}
	defer in.Close()

	out, err := destRoot.Create(destName)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	// Keep the source time so a copied import library can be compared with its DLL.
	if info, err := in.Stat(); err == nil {
		_ = destRoot.Chtimes(destName, info.ModTime(), info.ModTime())
	}
	return nil
}

func downloadReleaseArtifacts(repo, version, triplet, destDir, pinnedHash string) error {
	tag := "v" + strings.TrimPrefix(version, "v")
	if !tagPattern.MatchString(tag) {
		return fmt.Errorf("invalid release tag: %s", tag)
	}

	sumURL, err := releaseAssetURL(repo, tag, "SHA256SUMS")
	if err != nil {
		return err
	}
	sumData, err := httpGet(sumURL)
	if err != nil {
		return fmt.Errorf("fetch SHA256SUMS: %w", err)
	}

	archive := archiveName(triplet)
	archiveURL, err := releaseAssetURL(repo, tag, archive)
	if err != nil {
		return err
	}
	data, err := httpGet(archiveURL)
	if err != nil {
		return fmt.Errorf("fetch %s: %w", archive, err)
	}
	if err := verifyArchive(data, archive, sumData, pinnedHash); err != nil {
		return err
	}
	return extractTarGz(data, destDir)
}

// verifyArchive checks the archive against the release SHA256SUMS and, when given,
// against a hash the caller obtained out of band.
//
// SHA256SUMS comes from the same release as the archive, so on its own it detects
// corruption but not a replaced release asset; the pin covers that case.
func verifyArchive(data []byte, archive string, sumData []byte, pinnedHash string) error {
	expectedHash, err := lookupChecksum(sumData, archive)
	if err != nil {
		return err
	}
	if err := verifyDownloadSHA256(data, expectedHash); err != nil {
		return fmt.Errorf("verify %s: %w", archive, err)
	}
	if pinnedHash == "" {
		return nil
	}
	if err := verifyDownloadSHA256(data, pinnedHash); err != nil {
		return fmt.Errorf("verify %s against pinned -sha256: %w", archive, err)
	}
	return nil
}

func releaseAssetURL(repo, tag, asset string) (string, error) {
	if !repoPattern.MatchString(repo) {
		return "", fmt.Errorf("invalid GitHub repo: %q", repo)
	}
	if !tagPattern.MatchString(tag) {
		return "", fmt.Errorf("invalid release tag: %q", tag)
	}
	if !assetPattern.MatchString(asset) {
		return "", fmt.Errorf("invalid release asset: %q", asset)
	}
	raw := fmt.Sprintf("https://github.com/%s/releases/download/%s/%s", repo, tag, asset)
	parsed, err := url.Parse(raw)
	if err != nil {
		return "", err
	}
	if parsed.Scheme != "https" || parsed.Host != "github.com" {
		return "", fmt.Errorf("untrusted release URL host: %s", parsed.Host)
	}
	return parsed.String(), nil
}

func lookupChecksum(sumData []byte, archive string) (string, error) {
	scanner := bufio.NewScanner(bytes.NewReader(sumData))
	for scanner.Scan() {
		fields := strings.Fields(strings.TrimSpace(scanner.Text()))
		if len(fields) == 2 && fields[1] == archive {
			return fields[0], nil
		}
	}
	return "", fmt.Errorf("SHA256SUMS has no entry for %s", archive)
}

func verifyDownloadSHA256(data []byte, expectedHex string) error {
	sum := sha256.Sum256(data)
	got := hex.EncodeToString(sum[:])
	if !strings.EqualFold(got, expectedHex) {
		return fmt.Errorf("SHA256 mismatch: expected %s, got %s", expectedHex, got)
	}
	return nil
}

func httpGet(rawURL string) ([]byte, error) {
	parsed, err := url.Parse(rawURL)
	if err != nil {
		return nil, err
	}
	if parsed.Scheme != "https" || parsed.Host != "github.com" {
		return nil, fmt.Errorf("untrusted download host: %s", parsed.Host)
	}

	client := &http.Client{Timeout: httpTimeout}
	req, err := http.NewRequest(http.MethodGet, parsed.String(), nil)
	if err != nil {
		return nil, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("HTTP %d for %s", resp.StatusCode, rawURL)
	}
	return io.ReadAll(resp.Body)
}

func extractTarGz(data []byte, destDir string) error {
	destRoot, err := os.OpenRoot(destDir)
	if err != nil {
		return err
	}
	defer destRoot.Close()

	gr, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return err
	}
	defer gr.Close()

	tr := tar.NewReader(gr)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if hdr.Typeflag != tar.TypeReg {
			continue
		}
		name := filepath.Base(hdr.Name)
		if name == "." || name == "" {
			continue
		}
		clean := filepath.Clean(hdr.Name)
		if strings.Contains(clean, "..") || filepath.IsAbs(clean) {
			continue
		}

		out, err := destRoot.Create(name)
		if err != nil {
			return err
		}
		limited := io.LimitReader(tr, maxExtractFileSize+1)
		written, copyErr := io.Copy(out, limited)
		closeErr := out.Close()
		if copyErr != nil {
			return copyErr
		}
		if closeErr != nil {
			return closeErr
		}
		if written > maxExtractFileSize {
			return fmt.Errorf("archive entry %q exceeds size limit", name)
		}
		if err := destRoot.Chmod(name, filePerm); err != nil {
			return err
		}
	}
	return nil
}

func fatal(err error) {
	fmt.Fprintf(os.Stderr, "cyt-native-ensure: %v\n", err)
	os.Exit(1)
}
