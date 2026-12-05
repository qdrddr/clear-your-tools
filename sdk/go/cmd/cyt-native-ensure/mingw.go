package main

import (
	"bytes"
	"debug/pe"
	"encoding/binary"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

// cgo on Windows always drives a MinGW toolchain (gcc or clang), which cannot
// link the MSVC static library and does not find cyt_indexer.dll.lib through
// -lcyt_indexer. It needs a GNU-style import library, libcyt_indexer.a, for
// cyt_indexer.dll. Release archives that predate it only carry the MSVC files,
// so the import library is generated here from the DLL's export table.

const (
	peExportDirectoryIndex = 0
	peExportDirectorySize  = 40
	peSectionExecutable    = 0x20000000
	maxPEExports           = 1 << 16
	// The .def file is a private intermediate inside a fresh temp dir.
	tempFilePerm = 0o600

	// dlltool runs inside its private work dir and only ever sees these fixed
	// names, so no path from the environment reaches its command line.
	mingwDLLName        = "cyt_indexer.dll"
	mingwDefName        = "cyt_indexer.def"
	mingwImportLibFile  = "libcyt_indexer.a"
	dlltoolMachineARM64 = "arm64"
	dlltoolMachineX64   = "i386:x86-64"
)

type peExport struct {
	name string
	data bool
}

// ensureMinGWImportLib creates libcyt_indexer.a in dir when it is missing or older
// than the DLL it is derived from (a rebuilt DLL may export new symbols). A missing
// dlltool is reported as an error; the caller downgrades it to a warning because
// the other artifacts are still usable.
func ensureMinGWImportLib(dir, triplet string) error {
	importLib := filepath.Join(dir, mingwImportLibName(triplet))
	dll := filepath.Join(dir, sharedLibName(triplet))
	dllInfo, err := os.Stat(dll)
	if err != nil {
		return nil
	}
	if libInfo, err := os.Stat(importLib); err == nil && !libInfo.ModTime().Before(dllInfo.ModTime()) {
		return nil
	}
	exports, err := readPEExports(dll)
	if err != nil {
		return fmt.Errorf("read exports of %s: %w", dll, err)
	}
	dlltool, err := findDlltool(triplet)
	if err != nil {
		return err
	}

	work, err := os.MkdirTemp("", "cyt-implib-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(work)

	defPath := filepath.Join(work, mingwDefName)
	if err := os.WriteFile(defPath, moduleDefinition(mingwDLLName, exports), tempFilePerm); err != nil {
		return err
	}
	cmd := dlltoolCommand(dlltool, triplet, work)
	if output, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("%s: %w: %s", dlltool, err, strings.TrimSpace(string(output)))
	}
	return copyFile(filepath.Join(work, mingwImportLibFile), importLib)
}

func dlltoolMachine(triplet string) string {
	if strings.HasPrefix(triplet, "aarch64-") {
		return dlltoolMachineARM64
	}
	return dlltoolMachineX64
}

// dlltoolCandidates lists program names to try, target-prefixed first so a
// cross toolchain is preferred over a host tool of the wrong architecture.
func dlltoolCandidates(triplet string) []string {
	arch := "x86_64"
	if strings.HasPrefix(triplet, "aarch64-") {
		arch = "aarch64"
	}
	return []string{arch + "-w64-mingw32-dlltool", "llvm-dlltool", "dlltool"}
}

// findDlltool resolves the first dlltoolCandidates entry found on PATH.
func findDlltool(triplet string) (string, error) {
	candidates := dlltoolCandidates(triplet)
	for _, name := range candidates {
		if path, err := exec.LookPath(name); err == nil {
			return path, nil
		}
	}
	return "", fmt.Errorf("none of %s found on PATH (install llvm-mingw or MinGW-w64)",
		strings.Join(candidates, ", "))
}

// dlltoolCommand builds the dlltool run that turns mingwDefName into
// mingwImportLibFile inside work. program comes from findDlltool, which only
// resolves the fixed dlltoolCandidates names; every argument is a constant.
// Short options are the ones GNU dlltool and llvm-dlltool share.
func dlltoolCommand(program, triplet, work string) *exec.Cmd {
	var cmd *exec.Cmd
	if dlltoolMachine(triplet) == dlltoolMachineARM64 {
		cmd = exec.Command(program, "-m", dlltoolMachineARM64,
			"-d", mingwDefName, "-D", mingwDLLName, "-l", mingwImportLibFile)
	} else {
		cmd = exec.Command(program, "-m", dlltoolMachineX64,
			"-d", mingwDefName, "-D", mingwDLLName, "-l", mingwImportLibFile)
	}
	cmd.Dir = work
	return cmd
}

// moduleDefinition renders a .def file for dlltool.
func moduleDefinition(dllName string, exports []peExport) []byte {
	var buf bytes.Buffer
	fmt.Fprintf(&buf, "LIBRARY \"%s\"\nEXPORTS\n", dllName)
	for _, export := range exports {
		buf.WriteString(export.name)
		if export.data {
			buf.WriteString(" DATA")
		}
		buf.WriteByte('\n')
	}
	return buf.Bytes()
}

// readPEExports returns the named exports of a PE image.
func readPEExports(path string) ([]peExport, error) {
	file, err := pe.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()

	dirRVA, dirSize := peExportDirectory(file)
	if dirRVA == 0 {
		return nil, fmt.Errorf("no export directory")
	}
	dir, err := peReadRVA(file, dirRVA, peExportDirectorySize)
	if err != nil {
		return nil, err
	}
	functionCount := binary.LittleEndian.Uint32(dir[20:24])
	nameCount := binary.LittleEndian.Uint32(dir[24:28])
	functionsRVA := binary.LittleEndian.Uint32(dir[28:32])
	namesRVA := binary.LittleEndian.Uint32(dir[32:36])
	ordinalsRVA := binary.LittleEndian.Uint32(dir[36:40])
	if nameCount > maxPEExports || functionCount > maxPEExports {
		return nil, fmt.Errorf("implausible export count %d/%d", nameCount, functionCount)
	}

	functions, err := peReadRVA(file, functionsRVA, functionCount*4)
	if err != nil {
		return nil, err
	}
	names, err := peReadRVA(file, namesRVA, nameCount*4)
	if err != nil {
		return nil, err
	}
	ordinals, err := peReadRVA(file, ordinalsRVA, nameCount*2)
	if err != nil {
		return nil, err
	}

	exports := make([]peExport, 0, nameCount)
	for i := uint32(0); i < nameCount; i++ {
		name, err := peReadCString(file, binary.LittleEndian.Uint32(names[i*4:]))
		if err != nil {
			return nil, err
		}
		ordinal := uint32(binary.LittleEndian.Uint16(ordinals[i*2:]))
		if ordinal >= functionCount {
			return nil, fmt.Errorf("export %q has ordinal %d out of range", name, ordinal)
		}
		target := binary.LittleEndian.Uint32(functions[ordinal*4:])
		// A target inside the export directory is a forwarder string, not data.
		forwarded := target >= dirRVA && target < dirRVA+dirSize
		exports = append(exports, peExport{
			name: name,
			data: !forwarded && !peRVAExecutable(file, target),
		})
	}
	return exports, nil
}

func peExportDirectory(file *pe.File) (rva, size uint32) {
	switch header := file.OptionalHeader.(type) {
	case *pe.OptionalHeader64:
		if header.NumberOfRvaAndSizes > peExportDirectoryIndex {
			entry := header.DataDirectory[peExportDirectoryIndex]
			return entry.VirtualAddress, entry.Size
		}
	case *pe.OptionalHeader32:
		if header.NumberOfRvaAndSizes > peExportDirectoryIndex {
			entry := header.DataDirectory[peExportDirectoryIndex]
			return entry.VirtualAddress, entry.Size
		}
	}
	return 0, 0
}

func peSectionFor(file *pe.File, rva uint32) *pe.Section {
	for _, section := range file.Sections {
		size := max(section.VirtualSize, section.Size)
		if rva >= section.VirtualAddress && rva-section.VirtualAddress < size {
			return section
		}
	}
	return nil
}

func peRVAExecutable(file *pe.File, rva uint32) bool {
	section := peSectionFor(file, rva)
	return section != nil && section.Characteristics&peSectionExecutable != 0
}

func peReadRVA(file *pe.File, rva, length uint32) ([]byte, error) {
	section := peSectionFor(file, rva)
	if section == nil {
		return nil, fmt.Errorf("RVA %#x is outside every section", rva)
	}
	buf := make([]byte, length)
	if _, err := section.ReadAt(buf, int64(rva-section.VirtualAddress)); err != nil {
		return nil, fmt.Errorf("read %d bytes at RVA %#x: %w", length, rva, err)
	}
	return buf, nil
}

func peReadCString(file *pe.File, rva uint32) (string, error) {
	const maxSymbolLength = 4096
	section := peSectionFor(file, rva)
	if section == nil {
		return "", fmt.Errorf("RVA %#x is outside every section", rva)
	}
	offset := int64(rva - section.VirtualAddress)
	available := int64(section.Size) - offset
	if available <= 0 {
		return "", fmt.Errorf("RVA %#x has no file data", rva)
	}
	buf := make([]byte, min(available, maxSymbolLength))
	if _, err := section.ReadAt(buf, offset); err != nil {
		return "", fmt.Errorf("read string at RVA %#x: %w", rva, err)
	}
	end := bytes.IndexByte(buf, 0)
	if end <= 0 {
		return "", fmt.Errorf("unterminated or empty export name at RVA %#x", rva)
	}
	return string(buf[:end]), nil
}
