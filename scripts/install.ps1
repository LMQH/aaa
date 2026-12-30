# aaa 安装脚本：Windows（PowerShell 5.1+ / PowerShell 7）。
# 行为对齐 scripts/install.sh：从 GitHub Release 安装 wheel，自举 uv，校验 SHA256SUMS。
# 用法：powershell -ExecutionPolicy Bypass -File install.ps1 [-Version vX.Y.Z] [-Wheel 路径] [-Mirror cn|tuna|aliyun] [-IndexUrl URL]

param(
    [string]$Version = "",
    [string]$Wheel = "",
    [string]$Mirror = "",
    [string]$IndexUrl = "",
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Repo = "LMQH/aaa"
$Package = "amaterasu-agno-agent"

function Show-Usage {
    @"
用法: install.ps1 [选项]

  -Version vX.Y.Z   安装指定版本（默认最新稳定版）
  -Wheel 路径       直接安装本地 wheel（离线/冒烟用）
  -Mirror cn        使用国内镜像下载依赖（阿里，失败回退清华）
  -Mirror tuna      只用清华镜像
  -Mirror aliyun    只用阿里镜像
  -IndexUrl URL     指定 PyPI 索引地址
  -Help             显示本帮助

环境变量:
  UV_HTTP_TIMEOUT   下载依赖超时（秒），默认 60
"@ | Write-Host
}

function Get-CommandFilePath {
    param($Command)
    if ($null -eq $Command) { return $null }
    if ($Command.PSObject.Properties["Path"] -and $Command.Path) { return [string]$Command.Path }
    if ($Command.PSObject.Properties["Definition"] -and $Command.Definition) { return [string]$Command.Definition }
    return [string]$Command.Source
}

if ($Help) {
    Show-Usage
    return
}

# Windows PowerShell 5.1 默认可能不启用 TLS 1.2。
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
}

$indexes = @()
switch ($Mirror.ToLowerInvariant()) {
    "" { }
    "cn" { $indexes = @("https://mirrors.aliyun.com/pypi/simple", "https://pypi.tuna.tsinghua.edu.cn/simple") }
    "aliyun" { $indexes = @("https://mirrors.aliyun.com/pypi/simple", "https://pypi.tuna.tsinghua.edu.cn/simple") }
    "tuna" { $indexes = @("https://pypi.tuna.tsinghua.edu.cn/simple", "https://mirrors.aliyun.com/pypi/simple") }
    default { throw "未知镜像: $Mirror（可用 cn / tuna / aliyun）" }
}
if ($IndexUrl) {
    $indexes = @($IndexUrl)
}

if (-not $env:UV_HTTP_TIMEOUT) {
    $env:UV_HTTP_TIMEOUT = "60"
}

$entryPath = $env:PATH
$pathSep = [System.IO.Path]::PathSeparator
$homeDir = $env:USERPROFILE
if (-not $homeDir) { $homeDir = $HOME }
$localAppData = $env:LOCALAPPDATA
$binHint = [System.IO.Path]::Combine($homeDir, ".local", "bin")
function Get-RemoteFile {
    param([string]$Uri, [string]$OutFile)
    $headers = @{ "User-Agent" = "aaa-install/0.1" }
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest -Uri $Uri -OutFile $OutFile -UseBasicParsing -Headers $headers
            return
        } catch {
            if ($attempt -eq 3) {
                throw "下载 GitHub 发布文件失败：$Uri。请检查与 GitHub 的连接后重试。"
            }
            Start-Sleep -Seconds $attempt
        }
    }
}

function Get-LatestTag {
    try {
        $response = Invoke-WebRequest -Uri "https://github.com/$Repo/releases/latest" -Method Head -MaximumRedirection 10 -UseBasicParsing -Headers @{ "User-Agent" = "aaa-install/0.1" }
    } catch {
        return $null
    }
    $finalUri = $null
    $base = $response.BaseResponse
    if ($null -ne $base) {
        if ($null -ne $base.PSObject.Properties["ResponseUri"] -and $null -ne $base.ResponseUri) {
            $finalUri = $base.ResponseUri.AbsoluteUri
        } elseif ($null -ne $base.PSObject.Properties["RequestMessage"] -and $null -ne $base.RequestMessage -and $null -ne $base.RequestMessage.RequestUri) {
            $finalUri = $base.RequestMessage.RequestUri.AbsoluteUri
        }
    }
    if (-not $finalUri) {
        return $null
    }
    if ($finalUri -match "/releases/tag/([^/?#]+)") {
        return $Matches[1]
    }
    return $null
}

function Ensure-Uv {
    $found = Get-Command uv -ErrorAction SilentlyContinue
    if ($found) {
        return Get-CommandFilePath $found
    }
    Write-Host "未找到 uv，开始安装 ..."
    $installer = Invoke-WebRequest -Uri "https://astral.sh/uv/install.ps1" -UseBasicParsing
    $null = Invoke-Expression $installer.Content
    $candidates = @(
        [System.IO.Path]::Combine($homeDir, ".local", "bin"),
        [System.IO.Path]::Combine($homeDir, ".cargo", "bin")
    )
    if ($localAppData) {
        $candidates += [System.IO.Path]::Combine($localAppData, "uv", "bin")
    }
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) {
            $env:PATH = "$candidate$pathSep$env:PATH"
        }
    }
    $found = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $found) {
        throw "uv 安装失败；请手动安装 https://docs.astral.sh/uv/"
    }
    return Get-CommandFilePath $found
}

function Get-Sha256Hex {
    param([string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $hash = $sha.ComputeHash($stream)
        } finally {
            $stream.Dispose()
        }
    } finally {
        $sha.Dispose()
    }
    return ([System.BitConverter]::ToString($hash) -replace "-", "").ToLowerInvariant()
}

function Verify-Checksum {
    param([string]$SumsPath, [string]$WheelPath)
    if (-not (Test-Path $SumsPath) -or (Get-Item $SumsPath).Length -eq 0) {
        throw "SHA256SUMS 缺失或为空：$SumsPath"
    }
    $name = Split-Path -Leaf $WheelPath
    $expected = $null
    foreach ($raw in (Get-Content -Path $SumsPath -Encoding ASCII)) {
        $line = $raw.Trim()
        if (-not $line) { continue }
        $parts = $line -split "\s+", 2
        if ($parts.Count -lt 2) { continue }
        $candidate = $parts[1].Trim().TrimStart("*")
        if ($candidate -ceq $name) {
            $expected = $parts[0].Trim().ToLowerInvariant()
            break
        }
    }
    if (-not $expected) {
        throw "SHA256SUMS 不包含 $name"
    }
    $actual = Get-Sha256Hex $WheelPath
    if ($actual -ne $expected) {
        throw "校验失败：$name"
    }
}

function Quote-PowerShell {
    param([string]$Value)
    return ("'" + $Value.Replace("'", "''") + "'")
}

function Install-Wheel {
    param([string]$UvPath, [string]$WheelPath, [string[]]$Sources)
    $oldDefault = $env:UV_DEFAULT_INDEX
    $oldIndex = $env:UV_INDEX_URL
    $PSNativeCommandUseErrorActionPreference = $false
    try {
        if ($Sources.Count -gt 0) {
            foreach ($source in $Sources) {
                $label = if ($IndexUrl) { "指定依赖源" } else { "依赖源：$source" }
                Write-Host "安装 $Package（$label）..."
                $env:UV_DEFAULT_INDEX = $source
                $env:UV_INDEX_URL = $source
                & $UvPath tool install --force $WheelPath
                if ($LASTEXITCODE -eq 0) { return }
            }
        } else {
            Write-Host "安装 $Package（PyPI 官方源）..."
            & $UvPath tool install --force $WheelPath
            if ($LASTEXITCODE -eq 0) { return }
        }
        $details = "安装依赖失败（下载、超时或依赖解析有误）。"
        if ($IndexUrl -or $Mirror) {
            throw "$details 请检查指定的依赖源后，用原命令重试。"
        }
        $retry = "& ([scriptblock]::Create((Invoke-RestMethod 'https://github.com/$Repo/releases/latest/download/install.ps1'))) -Mirror cn"
        if ($Version) { $retry += " -Version " + (Quote-PowerShell $Version) }
        if ($Wheel) { $retry += " -Wheel " + (Quote-PowerShell $Wheel) }
        throw "$details`n可复制重试：$retry"
    } finally {
        if ($null -eq $oldDefault) {
            Remove-Item Env:UV_DEFAULT_INDEX -ErrorAction SilentlyContinue
        } else {
            $env:UV_DEFAULT_INDEX = $oldDefault
        }
        if ($null -eq $oldIndex) {
            Remove-Item Env:UV_INDEX_URL -ErrorAction SilentlyContinue
        } else {
            $env:UV_INDEX_URL = $oldIndex
        }
    }
}

$tmp = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "aaa-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

try {
    $wheelPath = $null
    $sumsPath = $null

    if ($Wheel) {
        if (-not (Test-Path -LiteralPath $Wheel)) {
            throw "wheel 不存在: $Wheel"
        }
        $wheelPath = (Resolve-Path -LiteralPath $Wheel).Path
        $candidate = [System.IO.Path]::Combine((Split-Path -Parent $wheelPath), "SHA256SUMS")
        if (Test-Path -LiteralPath $candidate) {
            $sumsPath = $candidate
        }
    } else {
        $tag = $Version.Trim()
        if ($tag) {
            if ($tag -notmatch "^v?\d+\.\d+\.\d+$") {
                throw "版本号格式应为 vX.Y.Z：$Version"
            }
            if (-not $tag.StartsWith("v")) { $tag = "v$tag" }
        } else {
            $tag = Get-LatestTag
            if (-not $tag) {
                throw "无法从 GitHub 确认最新版本。请检查连接，或用 -Version vX.Y.Z 指定版本。"
            }
        }
        $ver = $tag.Substring(1)
        $wheelName = "amaterasu_agno_agent-$ver-py3-none-any.whl"
        $wheelPath = [System.IO.Path]::Combine($tmp, $wheelName)
        $sumsPath = [System.IO.Path]::Combine($tmp, "SHA256SUMS")
        $baseUrl = "https://github.com/$Repo/releases/download/$tag"
        Write-Host "下载 $baseUrl/$wheelName"
        Get-RemoteFile -Uri "$baseUrl/$wheelName" -OutFile $wheelPath
        Write-Host "下载 $baseUrl/SHA256SUMS"
        Get-RemoteFile -Uri "$baseUrl/SHA256SUMS" -OutFile $sumsPath
    }

    if (-not $wheelPath -or -not (Test-Path -LiteralPath $wheelPath)) {
        throw "wheel 不存在: $Wheel"
    }

    if ($sumsPath) {
        Verify-Checksum -SumsPath $sumsPath -WheelPath $wheelPath
    } else {
        Write-Warning "未找到 SHA256SUMS，跳过 wheel 校验"
    }

    $uvPath = Ensure-Uv
    Install-Wheel -UvPath $uvPath -WheelPath $wheelPath -Sources $indexes

    $binOutput = (& $uvPath tool dir --bin 2>$null | Select-Object -First 1)
    $bin = $binHint
    if ($null -ne $binOutput -and ([string]$binOutput).Trim()) {
        $bin = ([string]$binOutput).Trim()
    }
    $env:PATH = "$bin$pathSep$env:PATH"

    $runPath = $null
    foreach ($name in @("aaa.exe", "aaa")) {
        $candidate = [System.IO.Path]::Combine($bin, $name)
        if (Test-Path -LiteralPath $candidate) {
            $runPath = $candidate
            break
        }
    }
    if (-not $runPath) {
        throw "安装未完成：找不到 $bin\aaa"
    }
    $checkLayout = $true
    if ($Version -or $Wheel) {
        $usage = & $runPath --help
        if ($LASTEXITCODE -ne 0) { throw "无法检查已安装的 aaa" }
        $checkLayout = [bool]($usage -match "--post-install")
    }
    if ($checkLayout) {
        if ($env:OS -eq "Windows_NT" -and [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected) {
            # 旧版更新器将脚本 stdin 指向 NUL；仅在有控制台时重新连接键盘。
            Push-Location -LiteralPath $bin
            try {
                & "$env:SystemRoot\System32\cmd.exe" /d /c '.\aaa.exe --post-install <CON'
            } finally {
                Pop-Location
            }
        } else {
            & $runPath --post-install
        }
        if ($LASTEXITCODE -ne 0) {
            throw "升级尚未完成，请在终端运行 aaa 完成数据迁移。"
        }
    }
    $versionOutput = & $runPath --version
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "aaa --version 失败（退出码 $exitCode）"
    }
    Write-Host "沙箱：Windows 原生当前没有 OS 沙箱，受限模式下的命令将逐条向你确认。"
    Write-Host "完成：$versionOutput"
    $alreadyInPath = ($entryPath -split [regex]::Escape($pathSep) |
        Where-Object { $_.Trim().TrimEnd("\", "/") -ieq $bin.TrimEnd("\", "/") })
    if (-not $alreadyInPath) {
        $prefix = Quote-PowerShell "$bin$pathSep"
        Write-Host ('在当前 PowerShell 运行：$env:PATH = ' + $prefix + ' + $env:PATH')
    }
} finally {
    if (Test-Path -LiteralPath $tmp) {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}
