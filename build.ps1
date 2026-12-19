# ============================================================
# fnMonitor 构建脚本 (Windows / PowerShell)
# 用法: 右键"使用 PowerShell 运行"，或在该目录执行 .\build.ps1
# 前提: 已安装 Python 3
#       fnpack：优先使用本目录 fnpack.exe，其次取 PATH 中的 fnpack
#       官方文档 https://developer.fnnas.com/docs/cli/fnpack/
# 产物:
#   fnmonitor-<版本>-x86.fpk       （GitHub 自分发 x86 包，TCP+socket 双模式）
#   fnmonitor-<版本>-arm.fpk      （GitHub 自分发 arm 包，TCP+socket 双模式）
#   fnmonitor.appstore.fpk        （商店通用包，platform=all，TCP 8777）
# ============================================================
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

# 探测可用的 Python 解释器：优先 py 启动器，其次 python3，最后 python（排除 WindowsApps 占位符）
$pyExe = $null
$pyCmd = Get-Command py -ErrorAction SilentlyContinue
if ($pyCmd) { $pyExe = $pyCmd.Source }
if (-not $pyExe) {
    foreach ($cand in @("python3", "python")) {
        $c = Get-Command $cand -ErrorAction SilentlyContinue
        if ($c -and $c.Source -notlike "*WindowsApps*") { $pyExe = $c.Source; break }
    }
}

Write-Host "[1/6] 从 ui-src 重建前端..." -ForegroundColor Cyan
# app/www/index.html 是 ui-src 的生成产物，直接改它会导致 CI 的
# 「index.html 与 ui-src 不一致」检查失败；打包前强制重建，避免产物漂移。
$sh = Get-Command sh -ErrorAction SilentlyContinue
if (-not $pyExe -and $sh) {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($py -and $py.Source -notlike "*WindowsApps*") {
        # Windows 通常只有 python.exe，这里临时造一个 python3 供 build_ui.sh 调用
        $shim = Join-Path $env:TEMP "fnm-py3shim"
        New-Item -ItemType Directory -Force $shim | Out-Null
        Copy-Item $py.Source (Join-Path $shim "python3.exe") -Force
        $env:PYTHONHOME = Split-Path $py.Source -Parent
        $env:PATH = "$shim;" + $env:PATH
        $pyExe = (Get-Command python3 -ErrorAction SilentlyContinue).Source
    }
}
if ($sh -and $pyExe -and $env:FNM_BUILD_UI_SH -eq "1") {
    # 仅当显式设置 FNM_BUILD_UI_SH=1 时才走 sh 分支：Git Bash 内 sh 的 PATH
    # 里 python3 是 WindowsApps 占位符（exit 9009），build_ui.sh 一调即挂。
    $env:PATH = "$env:TEMP\fnm-py3shim;" + $env:PATH
    & $sh.Source tools/build_ui.sh
    if ($LASTEXITCODE -ne 0) { throw "前端构建失败：请检查 ui-src/ 后重试" }
} elseif ($pyExe) {
    # 无 sh 的 Windows 环境：直接用等价的 Python 构建脚本
    & $pyExe tools/build_ui_win.py
    if ($LASTEXITCODE -ne 0) { throw "前端构建失败：请检查 ui-src/ 后重试" }
} else {
    Write-Host "  未找到 sh/python，跳过前端重建；请确认 app/www/index.html 与 ui-src 一致" -ForegroundColor Yellow
}

Write-Host "[2/6] 生成应用图标..." -ForegroundColor Cyan
if ($pyExe) { & $pyExe make_icon.py } else { python make_icon.py }
if ($LASTEXITCODE -ne 0) { throw "图标生成失败：请检查 Python 环境" }

# 清理 Python 字节码缓存：fnpack 会打包 app/ 下全部文件，__pycache__ 一旦残留（本地跑过服务/测试）就会混入 fpk
Write-Host "[3/6] 清理 Python 字节码缓存..." -ForegroundColor Cyan
Get-ChildItem -Path $root -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $root -Recurse -File -Include "*.pyc","*.pyo" -ErrorAction SilentlyContinue |
    Remove-Item -Force -ErrorAction SilentlyContinue
# 预检查：如果打包关键路径上还残留字节码，直接报错终止
$appPyc = Get-ChildItem -Path (Join-Path $root "app") -Recurse -File -Include "*.pyc","*.pyo" -ErrorAction SilentlyContinue
if ($appPyc) {
    Write-Host "[FATAL] app/ 下仍有残留 Python 字节码，必须清理后才能打包：" -ForegroundColor Red
    $appPyc | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    exit 1
}

Write-Host "[4/6] 检查 fnpack..." -ForegroundColor Cyan
# 优先使用 D:\CODE\KEY\fnpack.exe（1.3.4+，支持 --key/--cert 签名），其次项目目录本地版本
$candidates = @("D:\CODE\KEY\fnpack.exe", ".\fnpack.exe")
$fnpack = $null
foreach ($cand in $candidates) {
    if (Test-Path $cand) { $fnpack = $cand; break }
}
if (-not $fnpack) {
    $cmd = Get-Command fnpack -ErrorAction SilentlyContinue
    if ($cmd) { $fnpack = $cmd.Source }
}
if (-not $fnpack) {
    Write-Host "未找到 fnpack 命令。" -ForegroundColor Yellow
    Write-Host "  1) 下载 fnpack Windows 版: https://developer.fnnas.com/docs/cli/fnpack/" -ForegroundColor Yellow
    Write-Host "  2) 将 fnpack.exe 放到本目录或 D:\CODE\KEY\，或加入 PATH 后重试" -ForegroundColor Yellow
    exit 1
}
Write-Host "  使用 fnpack: $fnpack" -ForegroundColor Gray

Write-Host "[5/6] 读取 manifest 版本号..." -ForegroundColor Cyan
$manifestPath = Join-Path $root "manifest"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$orig = [System.IO.File]::ReadAllText($manifestPath, $utf8NoBom)
$version = ([regex]::Match($orig, '(?m)^version=(.+)$')).Groups[1].Value.Trim()
if (-not $version) {
    Write-Host "无法从 manifest 解析 version" -ForegroundColor Red
    exit 1
}
Write-Host "版本号: $version" -ForegroundColor Green

# 打包函数：切换 platform + fnpack build（所有包行为统一，无需环境变量）
function Build-Package {
    param(
        [string]$Platform,
        [string]$OutputName,
        [switch]$Sign
    )
    $manifestContent = [System.IO.File]::ReadAllText($manifestPath, $utf8NoBom)
    $swapped = [regex]::Replace($manifestContent, '(?m)^platform=.*$', "platform=$Platform")
    [System.IO.File]::WriteAllText($manifestPath, $swapped, $utf8NoBom)

    # 打包前再次清理 __pycache__
    Get-ChildItem (Join-Path $root "app") -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host "  打包中: platform=$Platform" -ForegroundColor Gray
    if ($Sign) {
        # 商店通用包：用开发者证书签名，通过 fnOS 应用中心审核
        $keyFile = "D:\CODE\KEY\developer.key"
        $certFile = "D:\CODE\KEY\developer.crt"
        if ((Test-Path $keyFile) -and (Test-Path $certFile)) {
            Write-Host "  签名: $keyFile / $certFile" -ForegroundColor Gray
            & $fnpack build --key $keyFile --cert $certFile
        } else {
            Write-Host "  警告：签名文件不存在，降级为不签名打包" -ForegroundColor Yellow
            & $fnpack build
        }
    } else {
        & $fnpack build
    }
    $exitCode = $LASTEXITCODE

    if ($exitCode -ne 0) { throw "fnpack build ($Platform) 失败 (exit=$exitCode)" }

    # fnpack 输出文件名基于 manifest 的 appname
    $appname = ([regex]::Match($swapped, '(?m)^appname=(.+)$')).Groups[1].Value.Trim()
    $defaultOut = "$appname.fpk"
    if (Test-Path $defaultOut) {
        if ($OutputName -and $OutputName -ne $defaultOut) {
            Move-Item -Force $defaultOut $OutputName
        }
        Write-Host "  -> $OutputName" -ForegroundColor Green
    } else {
        Write-Host "  警告：未找到 $defaultOut，请检查 fnpack 输出" -ForegroundColor Yellow
    }
}

try {
    Write-Host "[6/6] 打包三个版本..." -ForegroundColor Cyan

    # 1) x86 分发包
    Write-Host "`n  === 1/3 x86 分发包 ===" -ForegroundColor Cyan
    Build-Package -Platform "x86" -OutputName "fnmonitor-$version-x86.fpk"

    # 2) arm 分发包
    Write-Host "`n  === 2/3 arm 分发包 ===" -ForegroundColor Cyan
    Build-Package -Platform "arm" -OutputName "fnmonitor-$version-arm.fpk"

    # 3) 商店通用包（platform=all，带开发者签名，用于应用中心审核）
    Write-Host "`n  === 3/3 商店通用包 (appstore, signed) ===" -ForegroundColor Cyan
    Build-Package -Platform "all" -OutputName "fnmonitor.appstore.fpk" -Sign

} finally {
    # 无论成功与否，恢复源 manifest
    [System.IO.File]::WriteAllText($manifestPath, $orig, $utf8NoBom)
}

Write-Host ""
Write-Host "打包完成！" -ForegroundColor Green
Write-Host "  fnmonitor-$version-x86.fpk     （x86 分发包）" -ForegroundColor Green
Write-Host "  fnmonitor-$version-arm.fpk     （arm 分发包）" -ForegroundColor Green
Write-Host "  fnmonitor.appstore.fpk         （商店通用包，platform=all）" -ForegroundColor Green
