[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$GazeCutArguments
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repositoryRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonPath = Join-Path $repositoryRoot '.venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'GazeCut is not bootstrapped. Run .\scripts\bootstrap.ps1 first.'
}

& $pythonPath -m gazecut @GazeCutArguments
$gazecutExitCode = $LASTEXITCODE
exit $gazecutExitCode
