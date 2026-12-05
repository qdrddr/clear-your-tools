# Install Windows prerequisites for local prek / pre-commit hooks.
# Run from an elevated PowerShell if winget MSI installers prompt for UAC.
param(
    [switch]$SkipWinget,
    [switch]$SkipDocker
)

$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path

# Native ARM64 Windows (also when this shell runs emulated as x64).
$IsArm64 = ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') -or ($env:PROCESSOR_ARCHITEW6432 -eq 'ARM64')

# SHA-256 of every downloaded installer/archive (from the publishers' release metadata).
# Bump the version and the hash together.
$PinnedSha256 = @{
    'go1.26.7.windows-amd64.zip'           = 'f4f534a486e4bc3387fa18f08208f2f854b7aaea8a08f2a2d829a914a05abb11'  # pragma: allowlist secret
    'go1.26.7.windows-arm64.zip'           = '6f1b08de9e2dd94f69c52e524ab6834737275253291e8fd7f1c12ed4eceeda89'  # pragma: allowlist secret
    'llvm-mingw-20260616-ucrt-x86_64.zip'  = 'b9b68a4d276e16fa25802aaba458e4638f64b3884c290aaccdc2d87083b6ca35'  # pragma: allowlist secret
    'llvm-mingw-20260616-ucrt-aarch64.zip' = '312593669435bd0bfc1a43ac3fba23c8b27e0610bade88b2738e5a01702a99ba'  # pragma: allowlist secret
    'shfmt_v3.13.1_windows_amd64.exe'      = '60cd368533d0ad73fa86d93d5bbf95ef40587245ce684ed138c1b31557b5fe97'  # pragma: allowlist secret
    'cmake-4.4.2-windows-x86_64.zip'       = 'e8139d85b3813bc38833142ae1940472e9a587e9b5d2718ac1804c60f4e57a64'  # pragma: allowlist secret
    'cmake-4.4.2-windows-arm64.zip'        = '8502cf1c5b1984e439d13df154c3c28d080d706efd52db4de1bb3cc7022db521'  # pragma: allowlist secret
    'LLVM-22.1.8-win64.exe'                = '16e5709785fef73c854646241c4a92c5cd574318d1b33c63330dd7721903e55c'  # pragma: allowlist secret
    'LLVM-22.1.8-woa64.exe'                = '76f44ef1ba6eeb5a65904e9500f042f588fade49952778ce48f0374daa934396'  # pragma: allowlist secret
    'rtk-x86_64-pc-windows-msvc.zip'       = '350863b6a2ad31f6a359b4ce63a644e3fe859be6fd070dd0ea971b2bd4c0b971'  # pragma: allowlist secret
}

# Download $Uri to $OutFile and fail unless its SHA-256 matches $PinnedSha256 for the asset name.
function Get-VerifiedDownload([string]$Uri, [string]$OutFile) {
    $name = Split-Path $Uri -Leaf
    $expected = $PinnedSha256[$name]
    if (-not $expected) { throw "No pinned SHA-256 for $name; add it to PinnedSha256" }
    Invoke-WebRequest -Uri $Uri -OutFile $OutFile -UseBasicParsing
    $actual = (Get-FileHash -Algorithm SHA256 -Path $OutFile).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Remove-Item -Force $OutFile
        throw "SHA-256 mismatch for ${name}: expected $expected, got $actual"
    }
}

# Git for Windows bash. Get-Command bash returns WSL's System32\bash.exe first when WSL is
# installed (System32 precedes Git in PATH), which cannot see Windows-installed tools or paths.
function Resolve-GitBash {
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Git\bin\bash.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Git\bin\bash.exe')
    )
    if (${env:ProgramFiles(x86)}) {
        $candidates += Join-Path ${env:ProgramFiles(x86)} 'Git\bin\bash.exe'
    }
    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($git) {
        # <Git>\cmd\git.exe or <Git>\bin\git.exe -> <Git>\bin\bash.exe
        $candidates += Join-Path (Split-Path (Split-Path $git.Source)) 'bin\bash.exe'
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    $other = Get-Command bash -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Source -notlike "$env:WINDIR\*" -and $_.Source -notlike '*\WindowsApps\*'
    } | Select-Object -First 1
    if ($other) { return $other.Source }
    return $null
}

# Run Git Bash from the repo root and fail on a non-zero exit code
# ($ErrorActionPreference does not apply to native commands).
function Invoke-GitBash([string[]]$BashArgs) {
    $bash = Resolve-GitBash
    if (-not $bash) { throw 'Git Bash not found (install Git for Windows: winget install Git.Git)' }
    Push-Location $RepoRoot
    try {
        & $bash @BashArgs
        if ($LASTEXITCODE -ne 0) { throw "bash $($BashArgs -join ' ') failed with exit code $LASTEXITCODE" }
    }
    finally {
        Pop-Location
    }
}

# Git Bash login shells (-l) start in $HOME; this prefix returns to the repo root first.
$RepoRootPosix = '/' + $RepoRoot.Substring(0, 1).ToLowerInvariant() + $RepoRoot.Substring(2).Replace('\', '/')
$BashCdRepo = "cd '$RepoRootPosix' && "

function Add-UserPath([string[]]$Dirs) {
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    foreach ($dir in $Dirs) {
        if ((Test-Path $dir) -and ($userPath -notlike "*$dir*")) {
            $userPath = "$dir;$userPath"
        }
    }
    [Environment]::SetEnvironmentVariable('Path', $userPath, 'User')
}

$localBin = Join-Path $env:USERPROFILE '.local\bin'
$toolsRoot = Join-Path $env:USERPROFILE 'tools'
$goRoot = Join-Path $env:USERPROFILE 'go-sdk\go'
$llvmRoot = Join-Path $toolsRoot 'llvm'
$cmakeRoot = Join-Path $toolsRoot 'cmake'
$llvmMingwRoot = Join-Path $toolsRoot 'llvm-mingw'
if ($IsArm64) { $mingwArch = 'aarch64' } else { $mingwArch = 'x86_64' }
$ninjaDir = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages\Ninja-build.Ninja_Microsoft.Winget.Source_8wekyb3d8bbwe'

New-Item -ItemType Directory -Force -Path $localBin | Out-Null
New-Item -ItemType Directory -Force -Path $toolsRoot | Out-Null

Write-Host '==> Ensuring uv / prek (Python hook runner)'
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    winget install --id astral-sh.uv --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

Write-Host '==> Ensuring Git Bash (hooks invoke bash scripts)'
if (-not (Resolve-GitBash)) {
    winget install --id Git.Git --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

Write-Host '==> Ensuring Rust (cargo / maturin hooks)'
if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) {
    winget install --id Rustlang.Rustup --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}
if (Get-Command rustup -ErrorAction SilentlyContinue) {
    rustup default stable | Out-Null
}

Write-Host '==> Ensuring Go (sdk/go hooks)'
if (-not (Test-Path (Join-Path $goRoot 'bin\go.exe'))) {
    $goZip = Join-Path $env:TEMP 'go.zip'
    if ($IsArm64) { $goArch = 'arm64' } else { $goArch = 'amd64' }
    Get-VerifiedDownload "https://go.dev/dl/go1.26.7.windows-$goArch.zip" $goZip
    if (Test-Path (Split-Path $goRoot)) { Remove-Item -Recurse -Force (Split-Path $goRoot) }
    Expand-Archive -Path $goZip -DestinationPath (Split-Path $goRoot) -Force
    $extracted = Get-ChildItem (Split-Path $goRoot) -Directory | Select-Object -First 1
    if ($extracted.Name -ne 'go') {
        Rename-Item $extracted.FullName $goRoot
    }
}

Write-Host '==> Ensuring Node.js (TypeScript SDK hooks)'
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    winget install --id OpenJS.NodeJS.LTS --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

Write-Host '==> Ensuring PowerShell 7 (PSScriptAnalyzer local fallback)'
if (-not (Get-Command pwsh -ErrorAction SilentlyContinue)) {
    winget install --id Microsoft.PowerShell --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

Write-Host '==> Ensuring jq (export-rust-sbom / verify-pins)'
if (-not (Get-Command jq -ErrorAction SilentlyContinue) -and -not $SkipWinget) {
    winget install --id jqlang.jq --exact --accept-package-agreements --accept-source-agreements --disable-interactivity 2>&1 | Out-Null
}

Write-Host '==> Ensuring Go Task (all-fallow / Taskfile hooks)'
if (-not (Get-Command task -ErrorAction SilentlyContinue) -and -not $SkipWinget) {
    winget install --id Task.Task --exact --accept-package-agreements --accept-source-agreements --disable-interactivity 2>&1 | Out-Null
}

Write-Host '==> Ensuring Ninja (Windows compile_commands.json)'
if (-not (Get-Command ninja -ErrorAction SilentlyContinue) -and -not $SkipWinget) {
    winget install --id Ninja-build.Ninja --exact --accept-package-agreements --accept-source-agreements --disable-interactivity 2>&1 | Out-Null
}

Write-Host '==> Ensuring GNU make (local-dev-sdk-c)'
if (-not (Get-Command make -ErrorAction SilentlyContinue) -and -not $SkipWinget) {
    winget install --id ezwinports.make --exact --accept-package-agreements --accept-source-agreements --disable-interactivity 2>&1 | Out-Null
}

Write-Host "==> Ensuring llvm-mingw UCRT $mingwArch (Go CGO: gendef/dlltool)"
if (-not (Test-Path (Join-Path $llvmMingwRoot 'bin\gendef.exe'))) {
    $llvmMingwVersion = '20260616'
    $asset = "llvm-mingw-$llvmMingwVersion-ucrt-$mingwArch.zip"
    $url = "https://github.com/mstorsjo/llvm-mingw/releases/download/$llvmMingwVersion/$asset"
    $work = Join-Path $env:TEMP 'llvm-mingw-install'
    $zip = Join-Path $work $asset
    New-Item -ItemType Directory -Force -Path $work | Out-Null
    Get-VerifiedDownload $url $zip
    if (Test-Path $llvmMingwRoot) { Remove-Item -Recurse -Force $llvmMingwRoot }
    Expand-Archive -Path $zip -DestinationPath $work -Force
    $root = Get-ChildItem -Path $work -Directory | Where-Object { $_.Name -like 'llvm-mingw-*' } | Select-Object -First 1
    Move-Item $root.FullName $llvmMingwRoot
}

Write-Host '==> Ensuring shfmt + ast-grep (local hooks)'
$shfmt = Join-Path $localBin 'shfmt.exe'
if (-not (Test-Path $shfmt)) {
    # No windows_arm64 shfmt build is published; ARM64 Windows runs the amd64 binary emulated.
    Get-VerifiedDownload 'https://github.com/mvdan/sh/releases/download/v3.13.1/shfmt_v3.13.1_windows_amd64.exe' $shfmt
}
Write-Host '==> Ensuring ast-grep-cli 0.41.0 + basedpyright (matches CI / prek hooks)'
Push-Location $RepoRoot
try {
    uv sync --all-extras | Out-Null
    uv pip install 'ast-grep-cli==0.41.0' basedpyright | Out-Null
}
finally {
    Pop-Location
}

Write-Host '==> Ensuring cargo SBOM / audit CLIs (verify-pins, export-rust-sbom)'
if (-not (Get-Command cargo-cyclonedx -ErrorAction SilentlyContinue)) {
    cargo install cargo-cyclonedx --locked --version 0.5.9 | Out-Null
}
if (-not (Get-Command cargo-deny -ErrorAction SilentlyContinue)) {
    cargo install cargo-deny --locked --version 0.19.8 | Out-Null
}
if (-not (Get-Command cargo-audit -ErrorAction SilentlyContinue)) {
    cargo install cargo-audit --locked | Out-Null
}
if (-not (Get-Command cargo-udeps -ErrorAction SilentlyContinue)) {
    cargo install cargo-udeps --locked | Out-Null
}

Write-Host '==> Ensuring ShellCheck (shellcheck hook local fallback)'
if (-not (Get-Command shellcheck -ErrorAction SilentlyContinue)) {
    winget install --id koalaman.shellcheck --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

Write-Host '==> Ensuring portable CMake (sdk/c compile_commands.json hook)'
if (-not (Test-Path (Join-Path $cmakeRoot 'bin\cmake.exe'))) {
    $cmakeZip = Join-Path $env:TEMP 'cmake.zip'
    if ($IsArm64) { $cmakeArch = 'arm64' } else { $cmakeArch = 'x86_64' }
    Get-VerifiedDownload "https://github.com/Kitware/CMake/releases/download/v4.4.2/cmake-4.4.2-windows-$cmakeArch.zip" $cmakeZip
    Expand-Archive -Path $cmakeZip -DestinationPath $toolsRoot -Force
    $dir = Get-ChildItem $toolsRoot -Directory | Where-Object { $_.Name -like 'cmake-*' } | Select-Object -First 1
    Rename-Item $dir.FullName $cmakeRoot
}

Write-Host '==> Ensuring LLVM (clang-format / clang-tidy C SDK hooks)'
if (-not (Test-Path (Join-Path $llvmRoot 'bin\clang-format.exe'))) {
    if (-not $SkipWinget) {
        winget install --id LLVM.LLVM --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
    }
    if (-not (Test-Path (Join-Path $llvmRoot 'bin\clang-format.exe'))) {
        if ($IsArm64) { $llvmAsset = 'LLVM-22.1.8-woa64.exe' } else { $llvmAsset = 'LLVM-22.1.8-win64.exe' }
        $llvmExe = Join-Path $env:TEMP $llvmAsset
        Get-VerifiedDownload "https://github.com/llvm/llvm-project/releases/download/llvmorg-22.1.8/$llvmAsset" $llvmExe
        New-Item -ItemType Directory -Force -Path $llvmRoot | Out-Null
        Start-Process -FilePath $llvmExe -ArgumentList "/S", "/D=$llvmRoot" -Wait
    }
}

Write-Host '==> Ensuring cppcheck (C SDK hook; cpplint falls back to uv run cpplint)'
if (-not (Get-Command cppcheck -ErrorAction SilentlyContinue) -and -not $SkipWinget) {
    winget install --id Cppcheck.Cppcheck --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
}

if (-not $SkipDocker) {
    Write-Host '==> Optional: Docker Desktop (ShellCheck + PSScriptAnalyzer docker paths)'
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Write-Host '    Skipping auto-install (large). Install manually: winget install Docker.DockerDesktop'
    }
}

Add-UserPath @(
    $localBin,
    (Join-Path $env:USERPROFILE '.cargo\bin'),
    (Join-Path $goRoot 'bin'),
    (Join-Path $cmakeRoot 'bin'),
    (Join-Path $llvmRoot 'bin'),
    (Join-Path $llvmMingwRoot 'bin'),
    (Join-Path $llvmMingwRoot "$mingwArch-w64-mingw32\lib"),
    $ninjaDir,
    "${env:ProgramFiles}\LLVM\bin",
    "${env:ProgramFiles}\Cppcheck",
    "${env:ProgramFiles}\Go\bin"
)

Write-Host '==> Ensuring npm deps (fallow + TypeScript SDK + e2e/typescript)'
Push-Location $RepoRoot
try {
    npm ci | Out-Null
    Push-Location (Join-Path $RepoRoot 'sdk\typescript')
    try {
        npm ci | Out-Null
    }
    finally {
        Pop-Location
    }
    if (Resolve-GitBash) {
        $tsVersion = (Get-Content (Join-Path $RepoRoot 'sdk\typescript\package.json') -Raw | ConvertFrom-Json).version
        Invoke-GitBash @('-lc', "${BashCdRepo}export CYT_RELEASE_VERSION='$tsVersion' CYT_E2E_USE_WORKSPACE=1 && bash sdk/e2e/scripts/render-manifests.sh")
        Push-Location (Join-Path $RepoRoot 'sdk\e2e\typescript')
        try {
            if (Test-Path 'package-lock.json') { npm ci | Out-Null } else { npm install | Out-Null }
        }
        finally {
            Pop-Location
        }
    }
}
finally {
    Pop-Location
}

Write-Host '==> Ensuring Go SDK linter binaries'
$gitBash = Resolve-GitBash
if ($gitBash) {
    Invoke-GitBash @('-lc', ($BashCdRepo + 'source scripts/pre-commit-hooks/go-sdk-tools.sh && ensure_go_sdk_tool gofumpt "$GO_SDK_TOOL_GOFUMPT" && ensure_go_sdk_tool goimports "$GO_SDK_TOOL_GOIMPORTS" && ensure_go_critic_tool && ensure_go_sdk_tool gosec "$GO_SDK_TOOL_GOSEC" && ensure_go_sdk_tool staticcheck "$GO_SDK_TOOL_STATICCHECK"'))
}

Write-Host '==> Ensuring verify-pins / SBOM helper CLIs'
if ($gitBash) {
    Invoke-GitBash @('scripts/ci/install-verify-pins-tools.sh')
    Invoke-GitBash @('scripts/local/dev/heal-cargo-lock.sh')
}

Write-Host '==> Installing prek git hooks'
Push-Location $RepoRoot
try {
    uv run prek install | Out-Null
}
finally {
    Pop-Location
}

Write-Host '==> Ensuring rtk (optional output shortener used by many local hooks)'
$rtk = Join-Path $localBin 'rtk.exe'
if (-not (Test-Path $rtk)) {
    $rtkZip = Join-Path $env:TEMP 'rtk.zip'
    # Pinned tag (not releases/latest). Only an x86_64 build exists; ARM64 runs it emulated.
    Get-VerifiedDownload 'https://github.com/rtk-ai/rtk/releases/download/v1.3.0/rtk-x86_64-pc-windows-msvc.zip' $rtkZip
    $rtkDir = Join-Path $env:TEMP 'rtk-extract'
    Expand-Archive -Path $rtkZip -DestinationPath $rtkDir -Force
    Copy-Item (Join-Path $rtkDir 'rtk.exe') $rtk -Force
}

Write-Host '==> Optional: ripgrep (rtk filters)'
if (-not (Get-Command rg -ErrorAction SilentlyContinue)) {
    winget install --id BurntSushi.ripgrep.MSVC --exact --accept-package-agreements --accept-source-agreements --disable-interactivity 2>&1 | Out-Null
}

Write-Host ''
Write-Host 'Windows hook setup complete. Open a new terminal, then from the repo root:'
Write-Host '  .\.venv\Scripts\activate   # or rely on activate-venv.sh in prek hooks'
Write-Host '  scripts\pre-commit-hooks\prek-loop.cmd --short --one-run --changed-only --fail-fast -g py-dev'
Write-Host '  scripts\pre-commit-hooks\prek-loop-py-parallel.sh --short --one-run   # full Python, parallel unit shards + gherkin'
Write-Host '  scripts\pre-commit-hooks\prek-loop-py-parallel.sh --short --one-run --xdist   # parallel shards with pytest -n auto'
Write-Host '  scripts\pre-commit-hooks\prek-loop.cmd --short --one-run -g py         # pre-push gate'
Write-Host ''
Write-Host 'Optional: Docker Desktop for ShellCheck/PSSA docker paths (winget install Docker.DockerDesktop)'
