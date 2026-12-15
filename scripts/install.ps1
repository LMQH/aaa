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

$pathSep = [System.IO.Path]::PathSeparator
$homeDir = $env:USERPROFILE
if (-not $homeDir) { $homeDir = $HOME }
$localAppData = $env:LOCALAPPDATA
$binHint = [System.IO.Path]::Combine($homeDir, ".local", "bin")
$alreadyInPath = $false
foreach ($entry in ($env:Path -split [regex]::Escape($pathSep))) {
    if ($entry.Trim().TrimEnd("\") -ieq $binHint.TrimEnd("\")) {
        $alreadyInPath = $true
        break
    }
}

function Get-RemoteFile {
    param([string]$Uri, [string]$OutFile)
    $headers = @{ "User-Agent" = "aaa-install/0.1" }
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest -Uri $Uri -OutFile $OutFile -UseBasicParsing -Headers $headers
            return
        } catch {
            if ($attempt -eq 3) {
                throw "下载失败：$Uri（$($_.Exception.Message)）"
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
            $env:Path = "$candidate$pathSep$env:Path"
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

function Install-Wheel {
    param([string]$UvPath, [string]$WheelPath, [string[]]$Sources)
    $oldDefault = $env:UV_DEFAULT_INDEX
    $oldIndex = $env:UV_INDEX_URL
    try {
        if ($Sources.Count -gt 0) {
            foreach ($source in $Sources) {
                Write-Host "安装 $Package（依赖源：$source）..."
                $env:UV_DEFAULT_INDEX = $source
                $env:UV_INDEX_URL = $source
                & $UvPath tool install --force $WheelPath
                if ($LASTEXITCODE -eq 0) { return }
                Write-Host "该源安装失败：$source，尝试下一个 ..."
            }
            throw "安装失败。可尝试：`n  install.cmd -Mirror cn`n  `$env:UV_HTTP_TIMEOUT=180; .\install.ps1"
        }
        Write-Host "安装 $Package（PyPI 官方源）..."
        Write-Host "正在下载依赖；国内网络可用 -Mirror cn 换源。"
        & $UvPath tool install --force $WheelPath
        if ($LASTEXITCODE -ne 0) {
            throw "安装失败。可尝试：`n  install.cmd -Mirror cn`n  `$env:UV_HTTP_TIMEOUT=180; .\install.ps1"
        }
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
                throw "无法确定最新版本（网络或代理异常）；请用 -Version vX.Y.Z"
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
    $env:Path = "$bin$pathSep$env:Path"

    $runPath = $null
    $aaa = Get-Command aaa -ErrorAction SilentlyContinue
    if ($aaa) {
        $runPath = Get-CommandFilePath $aaa
    }
    if (-not $runPath) {
        foreach ($name in @("aaa.exe", "aaa")) {
            $candidate = [System.IO.Path]::Combine($bin, $name)
            if (Test-Path -LiteralPath $candidate) {
                $runPath = $candidate
                break
            }
        }
    }
    if (-not $runPath) {
        throw "安装完成，但 aaa 不在 PATH；可直接执行 $bin\aaa"
    }
    $versionOutput = & $runPath --version
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "aaa --version 失败（退出码 $exitCode）"
    }
    Write-Host "沙箱：Windows 原生当前没有 OS 沙箱，受限模式下的命令将逐条向你确认。"
    Write-Host "完成：$versionOutput"
    if (-not $alreadyInPath) {
        Write-Host "提示：把 $bin 加入 PATH 后，新终端即可直接运行 aaa"
    }
} finally {
    if (Test-Path -LiteralPath $tmp) {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}
