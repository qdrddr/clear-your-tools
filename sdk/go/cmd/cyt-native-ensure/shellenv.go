package main

import (
	"fmt"
	"strings"
)

const (
	shellAuto       = "auto"
	shellSh         = "sh"
	shellPowerShell = "powershell"
	shellCmd        = "cmd"
)

// resolveShell picks the syntax -print-env emits.
//
// Windows has no single answer: Git Bash and MSYS2 set SHELL or MSYSTEM and take
// POSIX `export`, while PowerShell and cmd.exe set neither.
func resolveShell(flagValue, goos string, getenv func(string) string) (string, error) {
	switch strings.ToLower(strings.TrimSpace(flagValue)) {
	case "", shellAuto:
		if goos == "windows" && getenv("SHELL") == "" && getenv("MSYSTEM") == "" {
			return shellPowerShell, nil
		}
		return shellSh, nil
	case shellSh, "bash", "zsh":
		return shellSh, nil
	case shellPowerShell, "pwsh":
		return shellPowerShell, nil
	case shellCmd:
		return shellCmd, nil
	default:
		return "", fmt.Errorf("-shell must be sh, powershell or cmd, got %q", flagValue)
	}
}

// cgoFlagField renders one CGO_* flag so the go command reads it back as a single
// field. The go command splits these variables on whitespace and accepts a field
// wrapped whole in single or double quotes, with no escapes inside.
func cgoFlagField(flag string) string {
	if !strings.ContainsAny(flag, " \t") {
		return flag
	}
	if !strings.Contains(flag, `"`) {
		return `"` + flag + `"`
	}
	return "'" + flag + "'"
}

// shellEnvLines returns the commands that point cgo at the native artifacts in dest.
//
// Only search paths are exported: cgo_lib.go already passes -lcyt_indexer and the
// system libraries, and the go command puts CGO_LDFLAGS ahead of them, so -L<dest>
// is what lets the linker resolve -lcyt_indexer outside the monorepo layout.
func shellEnvLines(dest, shell string) []string {
	vars := [][2]string{
		{"CGO_CFLAGS", cgoFlagField("-I" + dest)},
		{"CGO_LDFLAGS", cgoFlagField("-L" + dest)},
	}
	lines := make([]string, 0, len(vars))
	for _, kv := range vars {
		lines = append(lines, shellAssign(shell, kv[0], kv[1]))
	}
	return lines
}

func shellAssign(shell, name, value string) string {
	switch shell {
	case shellPowerShell:
		return fmt.Sprintf("$env:%s = '%s'", name, strings.ReplaceAll(value, "'", "''"))
	case shellCmd:
		return fmt.Sprintf(`set "%s=%s"`, name, value)
	default:
		return fmt.Sprintf("export %s='%s'", name, strings.ReplaceAll(value, "'", `'\''`))
	}
}

// printEnvHint is the command a user runs to apply -print-env in their shell.
func printEnvHint(shell string) string {
	switch shell {
	case shellPowerShell:
		return "go tool cyt-native-ensure --print-env | Invoke-Expression"
	case shellCmd:
		return `for /f "delims=" %i in ('go tool cyt-native-ensure --print-env --shell cmd') do %i`
	default:
		return `eval "$(go tool cyt-native-ensure --print-env)"`
	}
}
