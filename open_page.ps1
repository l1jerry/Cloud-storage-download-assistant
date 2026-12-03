# 启动后等本地服务就绪，再打开浏览器
$ErrorActionPreference = "SilentlyContinue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$urlFile = Join-Path $root "url.txt"

$url = $null
for ($i = 0; $i -lt 120; $i++) {
    if (Test-Path $urlFile) {
        $u = (Get-Content $urlFile -Raw).Trim()
        if ($u) {
            try {
                $r = Invoke-WebRequest ($u + "api/health") -UseBasicParsing -TimeoutSec 2
                if ($r.StatusCode -eq 200) { $url = $u; break }
            } catch { }
        }
    }
    Start-Sleep -Milliseconds 250
}
if (-not $url) { $url = "http://127.0.0.1:8770/" }

$cands = @(
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
    "$env:ProgramFiles\Mozilla Firefox\firefox.exe"
)
foreach ($exe in $cands) {
    if ($exe -and (Test-Path $exe)) { Start-Process $exe $url; exit }
}
Start-Process $url