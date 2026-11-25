# Install claunch as `claunch-nogil`: an editable uv tool on free-threaded
# CPython 3.14t, building zvec from source first (claunch-d18v8). The regular
# `claunch` tool environment is not touched. Windows counterpart of
# tools/install_freethreaded.sh.
#
# PyPI has no cp314t wheel and no sdist for zvec 0.7/0.8, and pyproject.toml caps
# zvec below 0.8, so `uv tool install -e ".[p2p]" --python 3.14t` cannot resolve
# on its own. This script builds a zvec wheel from the upstream git repository
# once, caches it, and installs the project with --overrides pointing zvec at
# that wheel. pyproject.toml stays unchanged.
#
# Usage:
#   pwsh -File tools\install_freethreaded.ps1 [-Rebuild] [-NoP2p | -RequireP2p]
#
# One feature is optional: the fast direct link between the browser page and
# the daemon. Without it the page still works and falls back to the relay
# server, which is slower. Building that link needs two system libraries (libsrtp2
# and OpenSSL) that are often missing, so the script checks for them first and tells you what to
# install, instead of finding out after the 9-minute build and quietly
# installing without it. The technical name for the feature is "p2p" (the
# `p2p` extra of this package, an extra set of dependencies).
#   -NoP2p       install without that feature, without asking
#   -RequireP2p  stop with exit code 1 when the feature cannot be built
#   (neither)    ask on a terminal; with no terminal (a pipeline, CI, a spawned
#                shell) stop instead of continuing without it
# The script installs without the feature only when -NoP2p or your answer said
# so, and the closing summary states whether it is in.
#
# Environment:
#   CLAUNCH_FT_ZVEC_REF    zvec git ref to build (default: the commit measured in README)
#   CLAUNCH_FT_ZVEC_REPO   zvec git URL (default: https://github.com/alibaba/zvec)
#   CLAUNCH_FT_WHEELS      wheel cache directory (default: %LOCALAPPDATA%\claunch\zvec-wheels,
#                          or <local app data>\claunch\zvec-wheels when that variable is empty)
#   CLAUNCH_FT_ZVEC_WHEEL  path to an existing cp314t zvec wheel; skips the build
#   CLAUNCH_FT_SRTP_VERSION  pylibsrtp version rebuilt and retagged for p2p (default: 1.0.0)
#   CLAUNCH_FT_ROOT        tool environment and bin (default: %LOCALAPPDATA%\claunch-nogil,
#                          or <local app data>\claunch-nogil when that variable is empty)
#   CLAUNCH_FT_SHIM_DIR    where claunch-nogil.cmd is written (default: ~/.local/bin)
#   CLAUNCH_FT_VCPKG_ROOT  the vcpkg tree holding srtp2.lib and libcrypto.lib; the
#                          same path -VcpkgRoot takes (claunch-0vtm9.1)
#
# -VcpkgRoot <path> says where vcpkg is installed. The script looks for
# `<path>\installed\<triplet>\lib\{srtp2.lib,libcrypto.lib}` there instead of
# guessing C:\vcpkg, and puts that lib directory and its sibling `include` on
# LIB and INCLUDE for the pylibsrtp build -- so the caller does not have to set
# those two variables by hand. When the libraries are missing it asks for the
# path and does the same thing with the answer.
#
# The tool environment lives in its own UV_TOOL_DIR/UV_TOOL_BIN_DIR under
# CLAUNCH_FT_ROOT, so `uv tool install` cannot replace the `claude-launcher`
# tool of the regular `claunch`. claunch-nogil.cmd sets PYTHON_GIL=0 and runs the
# claunch of that environment. Both commands share ~\.claude-launcher and port
# 8378: one daemon at a time. To go back: `claunch daemon restart`.
#
# Requires "Visual Studio Build Tools" with the C++ workload for the zvec build.
# Building zvec on Windows from this ref has not been run by the author of this
# script; the Linux path (install_freethreaded.sh) has. The part above the zvec
# build -- the p2p decision and its three branches -- does run off Windows under
# pwsh, which is how it is tested (claunch-fsn9f.1).
#
# --reinstall rebuilds the tool environment. --force is only needed when a
# claunch executable that uv did not create sits in the tool bin directory; the
# script does not pass it. The script never starts, stops or restarts the daemon.

param(
    [switch]$Rebuild,
    [switch]$NoP2p,
    [switch]$RequireP2p,
    [string]$VcpkgRoot
)

$ErrorActionPreference = 'Stop'

# The vcpkg tree, from the argument or the environment variable. Empty means
# "not told": the lookup then falls back to PATH and C:\vcpkg as before. A
# wrong -VcpkgRoot stops the run (the caller meant it); a wrong environment
# value only warns and is ignored, so a stale variable cannot block an
# install that never asked for vcpkg.
$VcpkgRootFromArgument = [bool]$VcpkgRoot
if (-not $VcpkgRoot -and $env:CLAUNCH_FT_VCPKG_ROOT) { $VcpkgRoot = $env:CLAUNCH_FT_VCPKG_ROOT }
if ($VcpkgRoot) {
    $VcpkgRoot = $VcpkgRoot.Trim().Trim('"')
    if (Test-Path -LiteralPath $VcpkgRoot) {
        $VcpkgRoot = (Resolve-Path -LiteralPath $VcpkgRoot).Path
    } elseif ($VcpkgRootFromArgument) {
        Write-Host "-VcpkgRoot not found: $VcpkgRoot"
        exit 2
    } else {
        Write-Host "CLAUNCH_FT_VCPKG_ROOT not found, ignoring it: $VcpkgRoot"
        $VcpkgRoot = ''
    }
}

if ($NoP2p -and $RequireP2p) {
    Write-Host '-NoP2p and -RequireP2p contradict each other; pass one'
    exit 2
}

# Where the per-user defaults live. That is $env:LOCALAPPDATA on Windows; the
# variable is empty on other hosts, and Join-Path refuses a null base, so the
# script used to throw while computing its defaults -- before the p2p decision
# and before saying anything useful, which made the decision branches
# unrunnable anywhere but Windows (claunch-fsn9f.1). GetFolderPath answers on
# every host: it reads LOCALAPPDATA on Windows and the XDG directory elsewhere.
function Get-LocalAppData {
    if ($env:LOCALAPPDATA) { return $env:LOCALAPPDATA }
    $folder = [Environment]::GetFolderPath('LocalApplicationData')
    if ($folder) { return $folder }
    return (Join-Path (Get-HomeDir) '.local/share')
}

# $HOME is empty in a spawned shell with no login state, and Join-Path refuses
# an empty base -- so the shim's default died the same way LOCALAPPDATA did, at
# line 88, before the decision (found in review). GetFolderPath answers from the
# passwd entry instead, so this resolves where $HOME does not.
function Get-HomeDir {
    if ($HOME) { return $HOME }
    $profile = [Environment]::GetFolderPath('UserProfile')
    if ($profile) { return $profile }
    return [IO.Path]::GetTempPath()
}

$LocalAppData = Get-LocalAppData

$ZvecRepo = if ($env:CLAUNCH_FT_ZVEC_REPO) { $env:CLAUNCH_FT_ZVEC_REPO } else { 'https://github.com/alibaba/zvec' }
$ZvecRef = if ($env:CLAUNCH_FT_ZVEC_REF) { $env:CLAUNCH_FT_ZVEC_REF } else { '8d4996924bce78f8b072a353803c305101bcc807' }
$CacheRoot = if ($env:CLAUNCH_FT_WHEELS) { $env:CLAUNCH_FT_WHEELS } else { Join-Path (Join-Path $LocalAppData 'claunch') 'zvec-wheels' }
$PythonSpec = '3.14t'
$SrtpVersion = if ($env:CLAUNCH_FT_SRTP_VERSION) { $env:CLAUNCH_FT_SRTP_VERSION } else { '1.0.0' }
$FtRoot = if ($env:CLAUNCH_FT_ROOT) { $env:CLAUNCH_FT_ROOT } else { Join-Path $LocalAppData 'claunch-nogil' }
$ShimDir = if ($env:CLAUNCH_FT_SHIM_DIR) { $env:CLAUNCH_FT_SHIM_DIR } else { Join-Path (Join-Path (Get-HomeDir) '.local') 'bin' }
$env:UV_TOOL_DIR = Join-Path $FtRoot 'tools'
$env:UV_TOOL_BIN_DIR = Join-Path $FtRoot 'bin'
New-Item -ItemType Directory -Force -Path $env:UV_TOOL_DIR, $env:UV_TOOL_BIN_DIR, $ShimDir | Out-Null

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

function Test-Command([string]$Name, [string]$Hint) {
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { throw "missing: $Name ($Hint)" }
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot
if (-not (Test-Path 'pyproject.toml')) { throw "pyproject.toml not found in $RepoRoot" }

Test-Command 'uv' 'https://docs.astral.sh/uv/'
Test-Command 'git' 'needed to fetch zvec and its submodules'

# One optional feature needs a system library: the fast direct link that lets
# the browser page talk to the daemon without going through the relay server.
# Without it everything still works; the page takes the relay path, which is
# slower. The check happens here — before the nine-minute zvec build — and a
# missing library asks what to do instead of quietly installing without the
# feature (claunch-fsn9f). Windows has no apt line, so the guide shows vcpkg.
# vcpkg has no winget package: the guide clones the repository and runs
# bootstrap-vcpkg.bat, as the official docs say (claunch-0vtm9). The port is
# `libsrtp`, not `libsrtp2`, and OpenSSL support is that port's `openssl`
# feature, so one `vcpkg install libsrtp[openssl]:x64-windows` brings both
# libraries the check below looks for.
# The vcpkg tree the caller named (-VcpkgRoot / CLAUNCH_FT_VCPKG_ROOT) is asked
# first: the caller knows where vcpkg is, and C:\vcpkg is only a guess
# (claunch-0vtm9.1).
function Find-VcpkgLibDir([string]$Root, [string]$Name) {
    if (-not $Root) { return $null }
    foreach ($triplet in @('x64-windows', 'x64-windows-static', 'x64-windows-static-md')) {
        $dir = Join-Path (Join-Path (Join-Path $Root 'installed') $triplet) 'lib'
        if (Test-Path -LiteralPath (Join-Path $dir $Name)) { return $dir }
    }
    $found = Get-ChildItem -Path (Join-Path $Root 'installed') -Filter $Name -Recurse -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($found) { return $found.DirectoryName }
    return $null
}

# Put the vcpkg lib and include directories on LIB and INCLUDE for this
# process, so the pylibsrtp build (cffi calling cl.exe directly) finds the
# headers and the import libraries without the caller exporting anything.
# Answers whether the tree actually holds srtp2.lib.
function Enable-VcpkgLibs([string]$Root) {
    $libDir = Find-VcpkgLibDir $Root 'srtp2.lib'
    if (-not $libDir) { return $false }
    $includeDir = Join-Path (Split-Path -Parent $libDir) 'include'
    function Add-PathEntry([string]$Current, [string]$Entry) {
        if (-not $Current) { return $Entry }
        if (($Current -split [IO.Path]::PathSeparator) -contains $Entry) { return $Current }
        return "$Current$([IO.Path]::PathSeparator)$Entry"
    }
    $env:LIB = Add-PathEntry $env:LIB $libDir
    if (Test-Path -LiteralPath $includeDir) { $env:INCLUDE = Add-PathEntry $env:INCLUDE $includeDir }
    return $true
}

function Get-P2pMissing {
    # srtp2.dll anywhere on PATH, or a static srtp2.lib from a vcpkg tree.
    $srtp2 = $null
    if ($VcpkgRoot) { $srtp2 = Find-VcpkgLibDir $VcpkgRoot 'srtp2.lib' }
    foreach ($dir in ($env:PATH -split [IO.Path]::PathSeparator)) {
        if ($srtp2) { break }
        if (-not $dir) { continue }
        $candidate = Join-Path $dir 'srtp2.dll'
        if (Test-Path -LiteralPath $candidate) { $srtp2 = $candidate; break }
    }
    if (-not $srtp2 -and $env:SystemDrive) {
        $vcpkgRoot = Join-Path $env:SystemDrive 'vcpkg'
        if (Test-Path -LiteralPath $vcpkgRoot) {
            $srtp2 = Get-ChildItem -Path $vcpkgRoot -Filter 'srtp2.lib' -Recurse -ErrorAction SilentlyContinue |
                Select-Object -First 1
        }
    }
    $hasPkgSrtp2 = $false
    if (Get-Command 'pkg-config' -ErrorAction SilentlyContinue) {
        & pkg-config --exists libsrtp2 2>$null
        $hasPkgSrtp2 = ($LASTEXITCODE -eq 0)
    }
    if (-not ($srtp2 -or $hasPkgSrtp2)) {
        return '이 컴퓨터에 libsrtp2(빠른 통신 기능이 쓰는 암호화 라이브러리)가 없어서, 브라우저와 데몬을 직접 연결하는 기능을 켤 수 없습니다.'
    }
    # pylibsrtp links libcrypto (OpenSSL) as well, so a machine with libsrtp2
    # and no OpenSSL import library passed the check above and then failed at
    # the link step. Look for libcrypto.lib on LIB, in a vcpkg tree, or ask
    # pkg-config.
    $libcrypto = $null
    if ($VcpkgRoot) { $libcrypto = Find-VcpkgLibDir $VcpkgRoot 'libcrypto.lib' }
    foreach ($dir in ("$env:LIB" -split [IO.Path]::PathSeparator)) {
        if ($libcrypto) { break }
        if (-not $dir) { continue }
        $candidate = Join-Path $dir 'libcrypto.lib'
        if (Test-Path -LiteralPath $candidate) { $libcrypto = $candidate; break }
    }
    if (-not $libcrypto -and $env:SystemDrive) {
        $vcpkgRoot = Join-Path $env:SystemDrive 'vcpkg'
        if (Test-Path -LiteralPath $vcpkgRoot) {
            $libcrypto = Get-ChildItem -Path $vcpkgRoot -Filter 'libcrypto.lib' -Recurse -ErrorAction SilentlyContinue |
                Select-Object -First 1
        }
    }
    $hasPkgCrypto = $false
    if (Get-Command 'pkg-config' -ErrorAction SilentlyContinue) {
        & pkg-config --exists libcrypto 2>$null
        $hasPkgCrypto = ($LASTEXITCODE -eq 0)
    }
    if (-not ($libcrypto -or $hasPkgCrypto)) {
        return '이 컴퓨터에 OpenSSL 개발 파일(libcrypto.lib)이 없어서, 브라우저와 데몬을 직접 연결하는 기능을 켤 수 없습니다.'
    }
    return ''
}

$Extras = '.[p2p]'
$P2pInstalled = $true
if (-not $NoP2p) {
    $p2pReason = Get-P2pMissing
    if ($p2pReason) {
        Write-Host @"
$p2pReason

무엇이 달라지나요:
  이 설치로 claunch는 그대로 동작합니다. 다만 웹 화면을 열어 둘 때, 브라우저와
  데몬이 서버를 거치지 않고 직접 연결되는 빠른 경로는 쓰지 못하고 중계 서버를
  거치는 느린 경로로 동작합니다. (이 기능의 이름은 p2p입니다.)

고치려면 아래 명령을 차례로 실행한 뒤 이 스크립트를 다시 실행하세요
(vcpkg를 이미 받아 두었으면 첫 줄은 건너뜁니다. <vcpkg root>는 vcpkg를 받은 폴더,
<저장소 루트>는 이 저장소를 체크아웃한 폴더입니다. 아래는 PowerShell 기준입니다):
    git clone https://github.com/microsoft/vcpkg.git
    cd vcpkg
    .\bootstrap-vcpkg.bat
    $env:VCPKG_ROOT = "<vcpkg root>"; $env:PATH = "$env:VCPKG_ROOT;$env:PATH"
    vcpkg install libsrtp[openssl]:x64-windows
    cd <저장소 루트>
    pwsh -File tools\install_freethreaded.ps1 -Rebuild -VcpkgRoot $env:VCPKG_ROOT

cmd에서 실행한다면 둘째·셋째 줄은 그대로 실행하고, 넷째 줄 대신
set VCPKG_ROOT=<vcpkg root>와 set PATH=%VCPKG_ROOT%;%PATH%를, 다섯째 줄은
.\vcpkg install ...로 적으세요. cmd.exe는 ;를 명령 구분자로 쓰지 않으므로
둘째·셋째 줄을 한 줄로 이어 붙이지 마세요.
부트스트랩은 vcpkg를 PATH에 넣지 않으므로 넷째 줄 없이는 vcpkg 명령이 실행되지
않습니다. 여섯째 줄이 필요한 이유는 cd vcpkg가 남아 있어 이 스크립트의 상대
경로가 그 폴더에 없기 때문입니다.

vcpkg는 winget으로 설치할 수 없습니다. 위 설치 절차는 공식 문서를 따릅니다:
    https://learn.microsoft.com/en-us/vcpkg/get_started/overview
포트 이름은 libsrtp2가 아니라 libsrtp이고, OpenSSL 지원은 그 포트의 기능(feature)입니다.
-VcpkgRoot를 주면 이 스크립트가 그 경로에서 라이브러리를 찾아 LIB와 INCLUDE를
직접 세웁니다. 손으로 환경변수를 붙이지 않아도 됩니다.

지금 어떻게 할까요?
  1) 이 기능 없이 설치를 마친다  (나중에 위 명령으로 추가할 수 있습니다)
  2) 여기서 멈춘다  (위 명령을 실행한 뒤 다시 실행하세요)
"@
        if ($RequireP2p) {
            Write-Host '멈춥니다 — -RequireP2p를 주셨습니다.'
            exit 1
        }
        $interactive = $false
        try { $interactive = -not [Console]::IsInputRedirected } catch { $interactive = $false }
        if (-not $interactive) {
            Write-Host '멈춥니다: 여기서는 물어볼 수 없습니다(터미널이 아닌 곳에서 실행 중). 이 기능 없이 설치하려면 -NoP2p를, vcpkg 경로를 알려 주려면 -VcpkgRoot <경로>를 붙여 다시 실행하세요.'
            exit 1
        }
        # vcpkg가 이미 설치돼 있을 수 있다: 경로를 받으면 그 자리에서 LIB와
        # INCLUDE를 세우고 다시 잰다. 그러면 손으로 환경변수를 붙이지 않고도
        # 이 실행이 그대로 p2p를 빌드한다 (claunch-0vtm9.1).
        if (-not $VcpkgRoot) {
            $givenRoot = Read-Host 'vcpkg를 설치한 폴더 경로 (모르면 그냥 Enter)'
            if ($givenRoot) { $givenRoot = $givenRoot.Trim().Trim('"') }
            if ($givenRoot -and (Test-Path -LiteralPath $givenRoot)) {
                $VcpkgRoot = (Resolve-Path -LiteralPath $givenRoot).Path
            } elseif ($givenRoot) {
                Write-Host "그 경로가 없습니다: $givenRoot"
            }
        }
        if ($VcpkgRoot -and (Enable-VcpkgLibs $VcpkgRoot)) {
            $p2pReason = Get-P2pMissing
            if (-not $p2pReason) {
                Write-Host "vcpkg 경로를 찾았습니다: $VcpkgRoot (LIB와 INCLUDE를 이 실행에 세웠습니다)"
            } else {
                Write-Host "vcpkg 경로는 있지만 필요한 라이브러리가 없습니다: $VcpkgRoot"
            }
        } elseif ($VcpkgRoot) {
            Write-Host "그 경로에서 srtp2.lib을 찾지 못했습니다: $VcpkgRoot"
        }
        if ($p2pReason) {
            $answer = ''
            while ($true) {
                $answer = Read-Host '번호를 고르세요 [1/2] (그냥 Enter: 2, 멈춤)'
                if ($answer -eq '1') { $Extras = '.'; $P2pInstalled = $false; break }
                if ($answer -eq '2' -or $answer -eq '') { Write-Host '멈춥니다.'; exit 1 }
                Write-Host '1 또는 2를 입력하세요.'
            }
        }
    } elseif ($VcpkgRoot) {
        # 확인을 이미 통과했더라도 경로를 받았으면 빌드에 쓰이도록 세운다:
        # 검사는 PATH의 srtp2.dll로 통과할 수 있지만 링크에는 .lib이 필요하다.
        Enable-VcpkgLibs $VcpkgRoot | Out-Null
    }
} else {
    $Extras = '.'
    $P2pInstalled = $false
}

Invoke-Native 'uv' @('python', 'install', $PythonSpec)

$Wheel = $env:CLAUNCH_FT_ZVEC_WHEEL
if (-not $Wheel) {
    # zvec builds with scikit-build-core; cmake and ninja come from the build
    # requirements. Only the MSVC C++ toolchain has to exist on the machine.
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $hasMsvc = (Get-Command cl -ErrorAction SilentlyContinue) -or
        ((Test-Path $vswhere) -and (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath))
    if (-not $hasMsvc) { throw 'missing: MSVC C++ build tools (install "Build Tools for Visual Studio" with the "Desktop development with C++" workload)' }

    $OutDir = Join-Path $CacheRoot $ZvecRef.Substring(0, [Math]::Min(12, $ZvecRef.Length))
    if ($Rebuild -and (Test-Path $OutDir)) { Remove-Item -Recurse -Force $OutDir }
    $found = Get-ChildItem -Path $OutDir -Filter 'zvec-*-cp314t-*.whl' -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $found) {
        New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
        $Src = Join-Path ([IO.Path]::GetTempPath()) ("zvec-src-" + [Guid]::NewGuid().ToString('N'))
        try {
            Write-Host "building zvec @ $ZvecRef for $PythonSpec (about 9 minutes on 4+ cores)"
            Invoke-Native 'git' @('clone', '--quiet', '--recursive', $ZvecRepo, $Src)
            Invoke-Native 'git' @('-C', $Src, 'checkout', '--quiet', $ZvecRef)
            Invoke-Native 'git' @('-C', $Src, 'submodule', 'update', '--quiet', '--init', '--recursive')
            Invoke-Native 'uv' @('build', '--wheel', '--python', $PythonSpec, '--out-dir', $OutDir, $Src)
        } finally {
            if (Test-Path $Src) { Remove-Item -Recurse -Force $Src -ErrorAction SilentlyContinue }
        }
        $found = Get-ChildItem -Path $OutDir -Filter 'zvec-*-cp314t-*.whl' | Select-Object -First 1
    }
    $Wheel = $found.FullName
}
if (-not (Test-Path $Wheel)) { throw "zvec wheel not found: $Wheel" }
$Wheel = (Resolve-Path $Wheel).Path
Write-Host "zvec wheel: $Wheel"

$Overrides = Join-Path ([IO.Path]::GetTempPath()) ("claunch-ft-overrides-" + [Guid]::NewGuid().ToString('N') + '.txt')
try {
    $uri = ([Uri]$Wheel).AbsoluteUri
    # ASCII without a byte-order mark: uv reads the file as plain requirements.
    $overrideLines = "zvec @ $uri`n"

    # p2p pulls pylibsrtp through aiortc. Its setup.py stamps every CPython
    # wheel `cp310-abi3`, and 3.14t refuses abi3 wheels, so uv builds it and
    # then rejects the result; the published win_amd64 wheel is abi3 as well
    # and is built against the limited API, which 3.14t does not have. cffi
    # compiles the extension without the limited API on 3.14t; only the tag is
    # wrong. Build it once from the sdist, retag it cp314-cp314t, cache it, and
    # override pylibsrtp to that wheel. Measured on Linux (install_freethreaded.sh);
    # this Windows path has not been run.
    if ($P2pInstalled) {
        $SrtpDir = Join-Path $CacheRoot "pylibsrtp-$SrtpVersion"
        if ($Rebuild -and (Test-Path $SrtpDir)) { Remove-Item -Recurse -Force $SrtpDir }
        $srtpFound = Get-ChildItem -Path $SrtpDir -Filter 'pylibsrtp-*-cp314t-*.whl' -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $srtpFound) {
            New-Item -ItemType Directory -Force -Path $SrtpDir | Out-Null
            Write-Host "building pylibsrtp $SrtpVersion for $PythonSpec"
            Invoke-Native 'uv' @('tool', 'run', '--python', $PythonSpec, 'pip', 'wheel', '--quiet', '--no-deps',
                '--no-binary', 'pylibsrtp', '--wheel-dir', $SrtpDir, "pylibsrtp==$SrtpVersion")
            $abi3 = Get-ChildItem -Path $SrtpDir -Filter "pylibsrtp-$SrtpVersion-*abi3*.whl" | Select-Object -First 1
            if (-not $abi3) { throw "pylibsrtp build left no abi3 wheel in $SrtpDir" }
            Invoke-Native 'uv' @('tool', 'run', '--python', $PythonSpec, 'wheel', 'tags', '--python-tag', 'cp314',
                '--abi-tag', 'cp314t', '--remove', $abi3.FullName)
            $srtpFound = Get-ChildItem -Path $SrtpDir -Filter 'pylibsrtp-*-cp314t-*.whl' | Select-Object -First 1
            if (-not $srtpFound) { throw "pylibsrtp wheel not found in $SrtpDir after the build" }
        }
        Write-Host "pylibsrtp wheel: $($srtpFound.FullName)"
        $overrideLines += "pylibsrtp @ $(([Uri]$srtpFound.FullName).AbsoluteUri)`n"
    }
    [IO.File]::WriteAllText($Overrides, $overrideLines, (New-Object Text.UTF8Encoding($false)))

    function Install-Tool([string]$Target) {
        Invoke-Native 'uv' @('tool', 'install', '--python', $PythonSpec, '--editable', $Target, '--reinstall', '--overrides', $Overrides)
    }

    # No fallback here. p2p was already decided above, so a failure now means
    # this machine differs from what the check reported; downgrading the
    # install on the way out would hide that (claunch-fsn9f). Retry with
    # -NoP2p to choose it.
    Install-Tool $Extras
} finally {
    Remove-Item -Force $Overrides -ErrorAction SilentlyContinue
}

$Shim = Join-Path $ShimDir 'claunch-nogil.cmd'
[IO.File]::WriteAllText($Shim, "@echo off`r`nset PYTHON_GIL=0`r`n`"$(Join-Path $env:UV_TOOL_BIN_DIR 'claunch.exe')`" %*`r`n", (New-Object Text.UTF8Encoding($false)))
Write-Host "wrote $Shim"

$toolDir = (& uv tool dir).Trim()
$toolPython = Join-Path $toolDir 'claude-launcher\Scripts\python.exe'
$env:PYTHON_GIL = '0'
$check = @'
import sys, sysconfig
import zvec
print("python:", sys.version.split()[0], "| Py_GIL_DISABLED =", sysconfig.get_config_var("Py_GIL_DISABLED"))
print("zvec:", getattr(zvec, "__version__", "?"), "| GIL enabled with PYTHON_GIL=0:", sys._is_gil_enabled())
'@
$check | & $toolPython -
if ($LASTEXITCODE -ne 0) { throw 'post-install check failed: zvec did not import in the tool environment' }

$P2pLine = if ($P2pInstalled) {
    '빠른 직접 연결 기능: 포함됨 (브라우저와 데몬이 중계 서버를 거치지 않고 연결될 수 있습니다)'
} else {
    '빠른 직접 연결 기능: 포함되지 않음. 이 설치는 중계 서버를 거치는 느린 경로로 동작합니다.' + [Environment]::NewLine +
    '  이 기능을 추가하려면: https://learn.microsoft.com/en-us/vcpkg/get_started/overview 대로 vcpkg를 설치하고(부트스트랩은 vcpkg를 PATH에 넣지 않으므로 그 폴더를 PATH에 넣거나 .\vcpkg로 실행합니다) vcpkg install libsrtp[openssl]:x64-windows 로 라이브러리를 갖춘 뒤, 저장소 루트에서 pwsh -File tools\install_freethreaded.ps1 -Rebuild -VcpkgRoot <vcpkg root>'
}

Write-Host @"

installed as claunch-nogil ($Shim). The regular claunch is unchanged and the
daemon is not restarted by this script. To run the daemon on 3.14t, restart it
yourself with:

    claunch-nogil daemon restart

$P2pLine

Only one daemon can use port 8378. Going back: claunch daemon restart
"@
