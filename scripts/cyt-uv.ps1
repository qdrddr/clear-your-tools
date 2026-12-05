# Dev checkout convenience wrapper - canonical script ships in src/cyt/hook/.
# No param() block: the automatic $args forwards everything verbatim, so PowerShell
# common parameters (-Verbose, -Debug, -ErrorAction, ...) reach cyt instead of being bound here.
$wrapper = Join-Path $PSScriptRoot "..\src\cyt\hook\uv.ps1"
& $wrapper @args
exit $LASTEXITCODE
