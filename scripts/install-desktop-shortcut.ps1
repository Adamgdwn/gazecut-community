[CmdletBinding()]
param(
    [string]$DesktopDirectory = [Environment]::GetFolderPath(
        [Environment+SpecialFolder]::DesktopDirectory
    ),
    [switch]$Force,
    [switch]$PassThru
)

$ErrorActionPreference = 'Stop'

$repositoryRoot = Split-Path -Parent $PSScriptRoot
$pythonwPath = Join-Path $repositoryRoot '.venv\Scripts\pythonw.exe'
$iconPath = Join-Path $repositoryRoot 'src\gazecut\resources\gazecut.ico'

if (-not (Test-Path -LiteralPath $pythonwPath -PathType Leaf)) {
    throw 'GazeCut is not bootstrapped. Run .\scripts\bootstrap.ps1 first.'
}
if (-not (Test-Path -LiteralPath $iconPath -PathType Leaf)) {
    throw "The GazeCut application icon is missing: $iconPath"
}
if (-not (Test-Path -LiteralPath $DesktopDirectory -PathType Container)) {
    throw "The Desktop directory does not exist: $DesktopDirectory"
}

$shortcutPath = Join-Path $DesktopDirectory 'GazeCut.lnk'
$shell = New-Object -ComObject WScript.Shell

if ((Test-Path -LiteralPath $shortcutPath -PathType Leaf) -and -not $Force) {
    $existingShortcut = $shell.CreateShortcut($shortcutPath)
    $sameTarget = $existingShortcut.TargetPath -eq $pythonwPath
    $sameWorkingDirectory = $existingShortcut.WorkingDirectory -eq $repositoryRoot
    if (-not ($sameTarget -and $sameWorkingDirectory)) {
        throw (
            "A different GazeCut shortcut already exists at $shortcutPath. " +
            'Use -Force only after confirming it may be replaced.'
        )
    }
}

$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $pythonwPath
$shortcut.Arguments = '-m gazecut'
$shortcut.WorkingDirectory = $repositoryRoot
$shortcut.IconLocation = "$iconPath,0"
$shortcut.Description = 'Launch GazeCut by Guided AI Labs'
$shortcut.WindowStyle = 1
$shortcut.Save()

$savedShortcut = $shell.CreateShortcut($shortcutPath)
if (
    $savedShortcut.TargetPath -ne $pythonwPath -or
    $savedShortcut.Arguments -ne '-m gazecut' -or
    $savedShortcut.WorkingDirectory -ne $repositoryRoot
) {
    throw "Windows did not save the GazeCut shortcut correctly: $shortcutPath"
}

Write-Host "GazeCut desktop shortcut installed: $shortcutPath"
if ($PassThru) {
    Get-Item -LiteralPath $shortcutPath
}
