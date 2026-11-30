param(
    [ValidateSet('all','voice','ui','origin','none')]
    [string]$Area = 'none',
    [string]$Wav
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv/Scripts/python.exe'
Push-Location -LiteralPath $root
try {
    if ($Area -in 'all','voice') {
        & $python -m py_compile app/voice.py app/live_audio.py app/clone_speech.py tools/asr_probe.py tools/tts_probe.py
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Write-Output '语音模块静态检查通过'
        if ($Wav) {
            & $python tools/asr_probe.py $Wav
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    }
    if ($Area -in 'all','ui') {
        node --check mobile/app.js
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Write-Output '手机 JavaScript 静态检查通过'
    }
    if ($Area -in 'all','origin') {
        & $python tools/origin_probe.py
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    if ($Area -eq 'none') { Write-Output '已跳过检查' }
} finally {
    Pop-Location
}
