param(
    [string]$Python = "py"
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Assets = Join-Path $Root "assets"
$Name = "impnlee RadioAI Mixer"

$files = @(
    "impnlee.ico",
    "impnlee-mark.png",
    "impnlee-mark-40.png",
    "impnlee-wordmark.png"
)
foreach ($f in $files) {
    if (-not (Test-Path (Join-Path $Assets $f))) {
        throw "Missing asset: assets\$f"
    }
}

$addData = @()
foreach ($f in $files) {
    $addData += "--add-data"
    $addData += (Join-Path $Assets $f) + ";assets"
}

$pyArgs = @(
    "-m", "PyInstaller",
    "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", $Name,
    "--icon", (Join-Path $Assets "impnlee.ico")
) + $addData + @(
    "--distpath", $Root,
    "--workpath", (Join-Path $Root "build"),
    "--specpath", (Join-Path $Root "build"),
    "--collect-all", "kokoro_onnx",
    "--collect-all", "piper_tts",
    "--collect-all", "espeakng_loader",
    "--collect-all", "phonemizer",
    "--collect-all", "onnxruntime",
    "--hidden-import", "soundfile",
    "--hidden-import", "sounddevice",
    "--hidden-import", "pymysql",
    (Join-Path $Root "run.py")
)

Write-Host "Building $Name.exe ..."
& $Python @pyArgs
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$exe = Join-Path $Root "$Name.exe"
if (-not (Test-Path $exe)) {
    throw "Build finished but $exe was not found"
}
Write-Host "Built: $exe"
