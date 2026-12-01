[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$temporaryDirectory = Join-Path (
    [System.IO.Path]::GetTempPath()
) "gazecut-shortcut-test-$([Guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $temporaryDirectory | Out-Null

try {
    & (Join-Path $PSScriptRoot 'install-desktop-shortcut.ps1') `
        -DesktopDirectory $temporaryDirectory

    $shortcutPath = Join-Path $temporaryDirectory 'GazeCut.lnk'
    if (-not (Test-Path -LiteralPath $shortcutPath -PathType Leaf)) {
        throw 'The shortcut installer did not create GazeCut.lnk.'
    }

    $repositoryRoot = Split-Path -Parent $PSScriptRoot
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $expectedTarget = Join-Path $repositoryRoot '.venv\Scripts\pythonw.exe'
    $expectedIcon = Join-Path $repositoryRoot 'src\gazecut\resources\gazecut.ico'

    if ($shortcut.TargetPath -ne $expectedTarget) {
        throw "Unexpected shortcut target: $($shortcut.TargetPath)"
    }
    if ($shortcut.Arguments -ne '-m gazecut') {
        throw "Unexpected shortcut arguments: $($shortcut.Arguments)"
    }
    if ($shortcut.WorkingDirectory -ne $repositoryRoot) {
        throw "Unexpected working directory: $($shortcut.WorkingDirectory)"
    }
    if ($shortcut.IconLocation -ne "$expectedIcon,0") {
        throw "Unexpected shortcut icon: $($shortcut.IconLocation)"
    }

    Write-Host 'Desktop shortcut validation passed.'
}
finally {
    if (Test-Path -LiteralPath $temporaryDirectory) {
        $resolvedTempRoot = [System.IO.Path]::GetFullPath(
            [System.IO.Path]::GetTempPath()
        ).TrimEnd('\')
        $resolvedTemporaryDirectory = (Resolve-Path -LiteralPath $temporaryDirectory).Path
        $isExpectedTestDirectory = (
            $resolvedTemporaryDirectory.StartsWith(
                "$resolvedTempRoot\",
                [System.StringComparison]::OrdinalIgnoreCase
            ) -and
            (Split-Path -Leaf $resolvedTemporaryDirectory).StartsWith(
                'gazecut-shortcut-test-',
                [System.StringComparison]::Ordinal
            )
        )
        if (-not $isExpectedTestDirectory) {
            throw "Refusing to remove unexpected test directory: $resolvedTemporaryDirectory"
        }
        Remove-Item -LiteralPath $temporaryDirectory -Recurse -Force
    }
}
