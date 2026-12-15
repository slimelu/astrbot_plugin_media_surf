param([Parameter(Mandatory=$true)][string]$ManifestPath)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null
$taskMethod = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and
    $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Await-OcrOperation($Operation, [Type]$ResultType) {
    $pendingTask = $taskMethod.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $pendingTask.Wait()
    return $pendingTask.Result
}
try {
    $manifestFile = Get-Item -LiteralPath $ManifestPath
    $workRoot = $manifestFile.Directory.FullName
    $manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.frames.Count -gt 300) { throw 'too_many_frames' }
    $ocrLanguage = New-Object Windows.Globalization.Language('zh-Hans-CN')
    $ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($ocrLanguage)
    if ($null -eq $ocrEngine) { throw 'ocr_language_unavailable' }
    $rows = New-Object 'System.Collections.Generic.List[object]'
    foreach ($frame in $manifest.frames) {
        if ($frame.name -notmatch '^frame_[0-9]{4}\.png$') { throw 'invalid_frame_name' }
        $framePath = [System.IO.Path]::GetFullPath((Join-Path $workRoot $frame.name))
        if ([System.IO.Path]::GetDirectoryName($framePath) -ne $workRoot) { throw 'invalid_frame_path' }
        $frameInfo = Get-Item -LiteralPath $framePath
        if (($frameInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'unsafe_frame' }
        $inputStream = $null
        $softwareBitmap = $null
        try {
            $storageFile = Await-OcrOperation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($framePath)) ([Windows.Storage.StorageFile])
            $inputStream = Await-OcrOperation ($storageFile.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
            $decoder = Await-OcrOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($inputStream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $softwareBitmap = Await-OcrOperation ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $recognized = Await-OcrOperation ($ocrEngine.RecognizeAsync($softwareBitmap)) ([Windows.Media.Ocr.OcrResult])
            $recognizedText = [string]$recognized.Text
            if ($recognizedText.Length -gt 1200) { $recognizedText = $recognizedText.Substring(0,1200) }
            $rows.Add(@{index=[int]$frame.index; text=$recognizedText})
        } finally {
            if ($null -ne $softwareBitmap) { $softwareBitmap.Dispose() }
            if ($null -ne $inputStream) { $inputStream.Dispose() }
            Remove-Item -LiteralPath $framePath -Force
        }
    }
    [Console]::WriteLine((@{language='zh-Hans-CN'; frames=$rows.ToArray()} | ConvertTo-Json -Depth 4 -Compress))
} catch {
    [Console]::WriteLine((@{error='local_ocr_failed'; exception=$_.Exception.GetType().Name; line=$_.InvocationInfo.ScriptLineNumber} | ConvertTo-Json -Compress))
    exit 1
}
