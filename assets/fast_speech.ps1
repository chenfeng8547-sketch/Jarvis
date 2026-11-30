$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Speech
$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $chinese = $voice.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'zh-CN' } | Select-Object -First 1
    if (-not $chinese) { throw 'No installed Chinese desktop voice' }
    $voice.SelectVoice($chinese.VoiceInfo.Name)
    while ($null -ne ($line = [Console]::ReadLine())) {
        $request = ConvertFrom-Json $line
        $memory = [IO.MemoryStream]::new()
        try {
            $voice.Rate = [int]$request.rate
            $voice.SetOutputToWaveStream($memory)
            $voice.Speak([string]$request.text)
            $voice.SetOutputToNull()
            [Console]::WriteLine([Convert]::ToBase64String($memory.ToArray()))
        } finally {
            $memory.Dispose()
        }
    }
} finally {
    $voice.Dispose()
}
