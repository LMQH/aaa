# aaa 卸载脚本：Windows（PowerShell 5.1+ / PowerShell 7）。
# 行为对齐 scripts/uninstall.sh：移除 uv 工具安装并彻底清理 ~/.aaa 数据目录。
# 用法：powershell -ExecutionPolicy Bypass -File uninstall.ps1 [-Yes] [-Help]

param(
    [switch]$Yes,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Package = "amaterasu-agno-agent"

function Show-Usage {
    @"
用法: uninstall.ps1 [选项]

  -Yes      跳过确认直接卸载（非交互环境必须）
  -Help     显示本帮助

已安装 aaa 时可直接运行命令：aaa uninstall [--yes]

环境变量:
  AAA_BASE_HOME  自定义数据根目录（默认 ~/.aaa）
"@ | Write-Host
}

function Normalize-PathValue {
    param([string]$PathValue)
    if (-not $PathValue) { return "" }
    try {
        $full = [System.IO.Path]::GetFullPath($PathValue)
    } catch {
        $full = $PathValue
    }
    if ($full.Length -gt 1) {
        $full = $full.TrimEnd('\', '/')
    }
    return $full
}

function Resolve-LinkTarget {
    param([string]$PathValue)
    $current = $PathValue
    for ($i = 0; $i -lt 16; $i++) {
        if (-not (Test-Path -LiteralPath $current)) { break }
        $item = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
        if (-not $item) { break }
        if (-not ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) { break }
        $linkTarget = $null
        if ($item.PSObject.Properties["Target"] -and $item.Target) {
            $linkTarget = [string](@($item.Target)[0])
        }
        if (-not $linkTarget) { break }
        if (-not [System.IO.Path]::IsPathRooted($linkTarget)) {
            $parent = Split-Path -Parent $current
            if (-not $parent) { $parent = "." }
            $linkTarget = [System.IO.Path]::Combine($parent, $linkTarget)
        }
        $current = [System.IO.Path]::GetFullPath($linkTarget)
    }
    return $current
}

function Remove-Target {
    param([string]$PathValue, [string]$ResolvedPath)
    $item = Get-Item -LiteralPath $PathValue -Force -ErrorAction SilentlyContinue
    if (-not $item) { return }
    $isLink = [bool]($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
    if ($isLink) {
        if ($ResolvedPath -and (Test-Path -LiteralPath $ResolvedPath)) {
            $targetItem = Get-Item -LiteralPath $ResolvedPath -Force
            if ($targetItem.PSIsContainer) {
                Remove-Item -LiteralPath $ResolvedPath -Recurse -Force
            } else {
                Remove-Item -LiteralPath $ResolvedPath -Force
            }
        }
        Remove-Item -LiteralPath $PathValue -Force
    } elseif ($item.PSIsContainer) {
        Remove-Item -LiteralPath $PathValue -Recurse -Force
    } else {
        Remove-Item -LiteralPath $PathValue -Force
    }
}

function Test-UnsafeTarget {
    param([string]$Target, [string]$HomeDir)
    if (-not $Target) { return $true }
    $normalized = Normalize-PathValue $Target
    $root = [System.IO.Path]::GetPathRoot($Target)
    if ($root -and ($normalized -ieq (Normalize-PathValue $root))) { return $true }
    if ($normalized -ieq $HomeDir) { return $true }
    return $false
}

function Find-Uv {
    $found = Get-Command uv -ErrorAction SilentlyContinue
    if ($found) {
        if ($found.PSObject.Properties["Path"] -and $found.Path) { return [string]$found.Path }
        if ($found.PSObject.Properties["Source"] -and $found.Source) { return [string]$found.Source }
    }
    $candidates = @(
        [System.IO.Path]::Combine($homeDir, ".local", "bin", "uv.exe"),
        [System.IO.Path]::Combine($homeDir, ".local", "bin", "uv"),
        [System.IO.Path]::Combine($homeDir, ".cargo", "bin", "uv.exe"),
        [System.IO.Path]::Combine($homeDir, ".cargo", "bin", "uv")
    )
    if ($env:LOCALAPPDATA) {
        $candidates += [System.IO.Path]::Combine($env:LOCALAPPDATA, "uv", "bin", "uv.exe")
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Find-Aaa {
    param([string]$ToolBin)
    $found = Get-Command aaa -ErrorAction SilentlyContinue
    if ($found) {
        if ($found.PSObject.Properties["Path"] -and $found.Path) { return [string]$found.Path }
        if ($found.PSObject.Properties["Source"] -and $found.Source) { return [string]$found.Source }
    }
    if ($ToolBin) {
        foreach ($name in @("aaa.exe", "aaa")) {
            $candidate = [System.IO.Path]::Combine($ToolBin, $name)
            if (Test-Path -LiteralPath $candidate) { return $candidate }
        }
    }
    return $null
}

if ($Help) {
    Show-Usage
    return
}

$homeDir = $env:USERPROFILE
if (-not $homeDir) { $homeDir = $HOME }
if (-not $homeDir) { throw "无法确定用户主目录" }
$homeDir = Normalize-PathValue $homeDir

$pathSep = [System.IO.Path]::PathSeparator
$localBin = [System.IO.Path]::Combine($homeDir, ".local", "bin")
$cargoBin = [System.IO.Path]::Combine($homeDir, ".cargo", "bin")
$env:PATH = "$localBin$pathSep$cargoBin$pathSep$env:PATH"

$dataRoot = $env:AAA_BASE_HOME
if (-not $dataRoot) {
    $dataRoot = [System.IO.Path]::Combine($homeDir, ".aaa")
} elseif ($dataRoot -eq "~") {
    $dataRoot = $homeDir
} elseif ($dataRoot.StartsWith("~/") -or $dataRoot.StartsWith("~\")) {
    $dataRoot = [System.IO.Path]::Combine($homeDir, $dataRoot.Substring(2))
}
$dataPath = Normalize-PathValue $dataRoot
$dataTarget = Normalize-PathValue (Resolve-LinkTarget $dataPath)
if (Test-UnsafeTarget -Target $dataTarget -HomeDir $homeDir) {
    [Console]::Error.WriteLine("拒绝删除不安全的目录：$dataTarget")
    exit 1
}

$uvPath = Find-Uv
$toolDir = $null
$toolBin = $null
$toolInstalled = $false
if ($uvPath) {
    $toolOutput = (& $uvPath tool dir 2>$null | Select-Object -First 1)
    if ($toolOutput) {
        $toolDir = ([string]$toolOutput).Trim()
        if (Test-Path -LiteralPath ([System.IO.Path]::Combine($toolDir, $Package))) {
            $toolInstalled = $true
        }
    }
    $binOutput = (& $uvPath tool dir --bin 2>$null | Select-Object -First 1)
    if ($binOutput) {
        $toolBin = ([string]$binOutput).Trim()
    }
}

$aaaBin = Find-Aaa -ToolBin $toolBin
$dataExists = ($null -ne (Get-Item -LiteralPath $dataPath -Force -ErrorAction SilentlyContinue)) -or (Test-Path -LiteralPath $dataPath)
$cachePath = Normalize-PathValue ([System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "aaa-render"))
$cacheTarget = Normalize-PathValue (Resolve-LinkTarget $cachePath)
$cacheExists = ($null -ne (Get-Item -LiteralPath $cachePath -Force -ErrorAction SilentlyContinue)) -or (Test-Path -LiteralPath $cachePath)

if (-not $dataExists -and -not $toolInstalled -and -not $cacheExists -and -not $aaaBin) {
    Write-Host "未发现 aaa 的安装或数据，无需卸载。"
    exit 0
}

if (-not $Yes) {
    if ([Console]::IsInputRedirected) {
        [Console]::Error.WriteLine("非交互环境无法确认；如确认卸载请加 -Yes。")
        exit 2
    }
    Write-Host "将删除以下内容："
    if ($dataExists) {
        if ($dataPath -ieq $dataTarget) {
            Write-Host "  - 数据与配置目录：$dataPath"
        } else {
            Write-Host "  - 数据与配置目录：$dataPath -> $dataTarget"
        }
    }
    if ($cacheExists) {
        Write-Host "  - 渲染缓存目录：$cachePath"
    }
    if ($toolInstalled) {
        Write-Host "  - 程序与 aaa 命令（uv 工具 $Package）"
    }
    $answer = Read-Host "确认卸载 aaa？[y/N]"
    if (@("y", "yes") -notcontains ([string]$answer).Trim().ToLowerInvariant()) {
        Write-Host "已取消，未删除任何内容。"
        exit 1
    }
}

# 已安装的新版命令自带完整卸载逻辑（含自定义数据目录）；旧版没有该子命令，走下方兜底。
if ($aaaBin -and (Test-Path -LiteralPath $aaaBin)) {
    $usageOutput = @(& $aaaBin --help 2>$null)
    $helpExit = $LASTEXITCODE
    if ($helpExit -eq 0 -and (($usageOutput -join "`n") -match "uninstall")) {
        & $aaaBin uninstall --yes
        exit $LASTEXITCODE
    }
}

$status = 0
if ($toolInstalled) {
    & $uvPath tool uninstall $Package
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine("移除程序失败；可手动运行 uv tool uninstall $Package。")
        $status = 1
    }
} elseif (-not $uvPath -and $aaaBin) {
    [Console]::Error.WriteLine("未找到 uv，无法移除 $aaaBin；请安装 uv 后运行 uv tool uninstall $Package。")
    $status = 1
}

if ($dataExists) {
    try {
        Remove-Target -PathValue $dataPath -ResolvedPath $dataTarget
    } catch {
        [Console]::Error.WriteLine("无法删除 $dataPath：$($_.Exception.Message)")
        $status = 1
    }
    if ((Test-Path -LiteralPath $dataPath) -or (Get-Item -LiteralPath $dataPath -Force -ErrorAction SilentlyContinue)) {
        [Console]::Error.WriteLine("删除未完成：$dataPath 仍存在。")
        $status = 1
    } else {
        Write-Host "已删除 $dataPath"
    }
}

if ($cacheExists) {
    try {
        Remove-Target -PathValue $cachePath -ResolvedPath $cacheTarget
    } catch {
        [Console]::Error.WriteLine("无法删除 $cachePath：$($_.Exception.Message)")
        $status = 1
    }
    if ((Test-Path -LiteralPath $cachePath) -or (Get-Item -LiteralPath $cachePath -Force -ErrorAction SilentlyContinue)) {
        [Console]::Error.WriteLine("删除未完成：$cachePath 仍存在。")
        $status = 1
    }
}

if ($status -eq 0) {
    Write-Host "aaa 已卸载。"
    Write-Host "未删除：uv 本身、共享 uv 缓存与各仓库内的项目级 .aaa/ 目录。"
}
exit $status
