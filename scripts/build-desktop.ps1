param(
    [Parameter(Mandatory=$true)][string]$FFmpegRoot,
    [string]$OutputDirectory,
    [switch]$ReuseBundle
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
if (!$OutputDirectory) { $OutputDirectory = Join-Path $Root '.artifacts/desktop' }
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
$work = Join-Path $OutputDirectory 'build'
$python = Join-Path $Root '.venv/Scripts/python.exe'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
$ffmpeg = Join-Path $FFmpegRoot 'bin/ffmpeg.exe'
$ffmpegLicense = Join-Path $FFmpegRoot 'LICENSE.txt'
$uv = Get-Command uv.exe
$uvDirectory = (& $python -c "import importlib.metadata as m; print(m.distribution('uv').locate_file('uv-0.12.17.dist-info/licenses'))").Trim()
foreach ($inputFile in $ffmpeg,$ffmpegLicense,$python,$compiler) {
    if (!(Test-Path -LiteralPath $inputFile -PathType Leaf)) { throw "缺少构建文件 $inputFile" }
}
New-Item -ItemType Directory -Force -Path $work | Out-Null
$originalPath = $env:PATH
$originalUtf8 = $env:PYTHONUTF8
$originalEncoding = $env:PYTHONIOENCODING
# Qt uses Windows' ICU. The Codex host also puts Poppler's incompatible ICU on PATH.
$env:PATH = (($env:PATH -split ';') | Where-Object { $_ -notmatch 'OpenAI\.CodexPrimaryRuntime.*\\poppler\\' }) -join ';'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
Push-Location -LiteralPath $Root
try {
    $bundleParent = Join-Path $work 'dist'
    $bundle = Join-Path $bundleParent 'Jarvis'
    if (!$ReuseBundle) {
        $params = @('-m','PyInstaller','--noconfirm','--onedir','--windowed','--name','Jarvis',
                    '--distpath',$bundleParent,'--workpath',(Join-Path $work 'scratch'),'--specpath',$work,
                    '--collect-all','sherpa_onnx','--collect-data','openwakeword',
                    '--exclude-module','openwakeword.train','--exclude-module','openwakeword.metrics',
                    '--hidden-import','keyring.backends.Windows','--hidden-import','win32timezone',
                    '--exclude-module','torch','--exclude-module','torchvision','--exclude-module','torchaudio',
                    '--exclude-module','matplotlib','--exclude-module','IPython','--exclude-module','pytest',
                    '--exclude-module','numba','--exclude-module','llvmlite','--exclude-module','transformers')
        $params += @('--add-data',"$Root/assets/prompts;assets/prompts")
        foreach ($source in 'desktop_prompt.txt','phone_prompt.txt','desktop.ps1') {
            $params += @('--add-data',"$Root/app/$source;.")
        }
        foreach ($source in 'audio.html','duplex_capture.js','avatar.webp','basketball-pet.webp','asr_hotwords.txt','app_voice_aliases.json','fast_speech.ps1','desktop-components.json') {
            $params += @('--add-data',"$Root/assets/$source;assets")
        }
        $params += @('--add-data',"$Root/mobile;mobile",'--add-data',"$Root/app/clone_speech.py;workers",
                     '--add-data',"$Root/app/desktop_runtime.py;workers",'--add-binary',"$ffmpeg;media",
                     '--add-data',"$ffmpegLicense;media",'--add-binary',"$($uv.Source);media")
        foreach ($license in 'LICENSE-APACHE','LICENSE-MIT') {
            $params += @('--add-data',"${uvDirectory}/$license;media/uv-licenses")
        }
        & $python @params 'app/jarvis.py'
        if ($LASTEXITCODE -ne 0) { throw 'Jarvis 可执行程序构建失败' }
    }
    if (!(Test-Path -LiteralPath (Join-Path $bundle 'Jarvis.exe'))) { throw '找不到已生成的桌面程序' }
    foreach ($unused in '_internal/icuuc.dll','_internal/icudt78.dll') {
        $file = Join-Path $bundle $unused
        if (Test-Path -LiteralPath $file -PathType Leaf) { Remove-Item -LiteralPath $file }
    }
    $setupSource = Join-Path $PSScriptRoot 'JarvisSetup.cs'
    $uninstaller = Join-Path $bundle 'JarvisUninstall.exe'
    & $compiler /nologo /target:winexe /platform:x64 /codepage:65001 /define:UNINSTALLER /reference:Microsoft.CSharp.dll "/out:$uninstaller" $setupSource
    if ($LASTEXITCODE -ne 0) { throw '卸载程序构建失败' }
    Copy-Item -LiteralPath 'docs/WINDOWS_DESKTOP.md' -Destination $bundle
    $notice = Join-Path $bundle 'FFmpeg-build.txt'
    & $ffmpeg -version | Set-Content -LiteralPath $notice -Encoding utf8
    if ($LASTEXITCODE -ne 0) { throw 'FFmpeg 自检失败' }
    $payloadBase = Join-Path $work 'Jarvis.payload'
    $payload = "$payloadBase.zip"
    & $python -c 'import shutil,sys; shutil.make_archive(sys.argv[1], "zip", sys.argv[2])' $payloadBase $bundle
    if ($LASTEXITCODE -ne 0) { throw '安装包压缩失败' }
    $installer = Join-Path $OutputDirectory 'Jarvis-Setup-x64.exe'
    & $compiler /nologo /target:winexe /platform:x64 /codepage:65001 /reference:Microsoft.CSharp.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll "/resource:$payload,Jarvis.Package" "/out:$installer" $setupSource
    if ($LASTEXITCODE -ne 0) { throw 'Windows 安装器构建失败' }
    Get-FileHash -Algorithm SHA256 -LiteralPath $installer
} finally {
    Pop-Location
    $env:PATH = $originalPath
    $env:PYTHONUTF8 = $originalUtf8
    $env:PYTHONIOENCODING = $originalEncoding
}
