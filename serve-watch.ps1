param(
    [int]$RestartDelaySec = 10,
    [string]$Python = "C:\Tools\Python\python.exe"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $root "data"
$stdout = Join-Path $data "iabot-watch.stdout.log"
$stderr = Join-Path $data "iabot-watch.stderr.log"

New-Item -ItemType Directory -Force -Path $data | Out-Null
Set-Location $root

while ($true) {
    Add-Content -LiteralPath $stdout -Value "[$(Get-Date -Format o)] starting iabot serve"
    try {
        & $Python -u -m iabot serve --no-browser >> $stdout 2>> $stderr
        $code = $LASTEXITCODE
    } catch {
        Add-Content -LiteralPath $stderr -Value "[$(Get-Date -Format o)] launcher exception: $($_.Exception.Message)"
        $code = 1
    }
    Add-Content -LiteralPath $stdout -Value "[$(Get-Date -Format o)] iabot exited with code $code; restarting in $RestartDelaySec seconds"
    Start-Sleep -Seconds ([Math]::Max(1, $RestartDelaySec))
}
