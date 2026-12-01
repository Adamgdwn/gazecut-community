[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Medium')]
param(
    [string]$PackageRoot = $PSScriptRoot,
    [string]$ApplicationsRoot = (Join-Path $env:LOCALAPPDATA 'Programs\GazeCut'),
    [string]$StartMenuDirectory = (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'),
    [string]$DesktopDirectory = [Environment]::GetFolderPath(
        [Environment+SpecialFolder]::DesktopDirectory
    ),
    [switch]$NoDesktopShortcut,
    [switch]$ReplaceShortcuts,
    [switch]$PassThru,
    [switch]$Interactive
)

$ErrorActionPreference = 'Stop'
$managedShortcutPrefix = 'Managed by the GazeCut package installer'

function Get-AbsolutePath {
    param([Parameter(Mandatory)][string]$Path)

    return [IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
}

function Assert-DirectChildPath {
    param(
        [Parameter(Mandatory)][string]$Parent,
        [Parameter(Mandatory)][string]$Child,
        [Parameter(Mandatory)][string]$Kind
    )

    $parentPath = Get-AbsolutePath -Path $Parent
    $childPath = Get-AbsolutePath -Path $Child
    $childParent = [IO.Path]::GetDirectoryName($childPath)
    if (-not $childParent.Equals($parentPath, [StringComparison]::OrdinalIgnoreCase)) {
        throw "$Kind must be one direct child of the GazeCut applications directory."
    }
}

function Assert-GazeCutApplicationsRoot {
    param([Parameter(Mandatory)][string]$Path)

    $rootPath = Get-AbsolutePath -Path $Path
    if (-not (Split-Path -Leaf $rootPath).Equals(
        'GazeCut',
        [StringComparison]::OrdinalIgnoreCase
    )) {
        throw 'The applications directory must end in a dedicated GazeCut folder.'
    }
    if ([string]::IsNullOrWhiteSpace((Split-Path -Parent $rootPath))) {
        throw 'The applications directory is too broad.'
    }
}

function Assert-FileHash {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Expected,
        [Parameter(Mandatory)][string]$Kind
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "The package is missing $Kind."
    }
    if ($Expected -notmatch '^[a-fA-F0-9]{64}$') {
        throw "The package manifest has an invalid hash for $Kind."
    }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    if (-not $actual.Equals($Expected, [StringComparison]::OrdinalIgnoreCase)) {
        throw "The package integrity check failed for $Kind."
    }
}

function Get-ValidatedPackage {
    param([Parameter(Mandatory)][string]$Root)

    $rootPath = Get-AbsolutePath -Path $Root
    if (-not (Test-Path -LiteralPath $rootPath -PathType Container)) {
        throw 'The GazeCut package directory does not exist.'
    }
    if (
        ((Get-Item -LiteralPath $rootPath -Force).Attributes -band
            [IO.FileAttributes]::ReparsePoint) -ne 0
    ) {
        throw 'The GazeCut package directory cannot be a filesystem link.'
    }
    $manifestPath = Join-Path $rootPath 'BUILD_MANIFEST.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'The GazeCut package is missing BUILD_MANIFEST.json.'
    }
    if ((Get-Item -LiteralPath $manifestPath).Length -gt 131072) {
        throw 'The GazeCut build manifest is unexpectedly large.'
    }
    try {
        $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    }
    catch {
        throw 'The GazeCut build manifest is not readable JSON.'
    }
    if (
        $manifest.schema_version -ne 2 -or
        $manifest.application.name -ne 'GazeCut' -or
        $manifest.application.platform -ne 'windows-x64'
    ) {
        throw 'The package manifest does not describe GazeCut for Windows x64.'
    }
    if ($manifest.validation.packaged_transcription_runtime -ne $true) {
        throw 'The package was not verified with its local transcription runtime.'
    }
    if ($manifest.validation.packaged_transcription_inference -ne $true) {
        throw 'The package was not verified with a local transcription inference.'
    }
    $version = [string]$manifest.application.version
    if (
        $version.Length -gt 64 -or
        $version -notmatch '^[A-Za-z0-9][A-Za-z0-9.-]*$' -or
        $version.Contains('..')
    ) {
        throw 'The package version cannot be used as a safe installation directory.'
    }
    $sourceCommit = [string]$manifest.application.source_commit
    if ($sourceCommit -notmatch '^[a-f0-9]{40}$') {
        throw 'The package source commit is invalid.'
    }
    $installId = "$version-$($sourceCommit.Substring(0, 12))"

    $executablePath = Join-Path $rootPath 'GazeCut.exe'
    $installerPath = Join-Path $rootPath 'Install-GazeCut.ps1'
    $uninstallerPath = Join-Path $rootPath 'Uninstall-GazeCut.ps1'
    Assert-FileHash `
        -Path $executablePath `
        -Expected ([string]$manifest.assets.gazecut_exe_sha256) `
        -Kind 'GazeCut.exe'
    Assert-FileHash `
        -Path $installerPath `
        -Expected ([string]$manifest.assets.windows_installer_sha256) `
        -Kind 'Install-GazeCut.ps1'
    Assert-FileHash `
        -Path $uninstallerPath `
        -Expected ([string]$manifest.assets.windows_uninstaller_sha256) `
        -Kind 'Uninstall-GazeCut.ps1'

    $reparsePoint = Get-ChildItem -LiteralPath $rootPath -Recurse -Force |
        Where-Object { ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 } |
        Select-Object -First 1
    if ($null -ne $reparsePoint) {
        throw 'The GazeCut package contains an unsupported filesystem link.'
    }

    return [pscustomobject]@{
        Root = $rootPath
        Version = $version
        SourceCommit = $sourceCommit
        InstallId = $installId
        ManifestPath = $manifestPath
        ExecutablePath = $executablePath
    }
}

function Assert-ShortcutCanBeManaged {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$ExpectedTarget
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $sameTarget = $shortcut.TargetPath.Equals(
        $ExpectedTarget,
        [StringComparison]::OrdinalIgnoreCase
    )
    $managed = $shortcut.Description.StartsWith(
        $managedShortcutPrefix,
        [StringComparison]::Ordinal
    )
    if (-not ($sameTarget -or $managed -or $ReplaceShortcuts)) {
        throw (
            "A different shortcut already exists at $Path. " +
            'Use -ReplaceShortcuts only after confirming it may be replaced.'
        )
    }
}

function Set-ManagedShortcut {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Target,
        [Parameter(Mandatory)][string]$WorkingDirectory,
        [Parameter(Mandatory)][string]$InstallId
    )

    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $shortcut.TargetPath = $Target
    $shortcut.Arguments = ''
    $shortcut.WorkingDirectory = $WorkingDirectory
    $shortcut.IconLocation = "$Target,0"
    $shortcut.Description = "$managedShortcutPrefix · $InstallId"
    $shortcut.WindowStyle = 1
    $shortcut.Save()

    $saved = $shell.CreateShortcut($Path)
    if (
        -not $saved.TargetPath.Equals($Target, [StringComparison]::OrdinalIgnoreCase) -or
        $saved.Arguments -ne '' -or
        -not $saved.WorkingDirectory.Equals(
            $WorkingDirectory,
            [StringComparison]::OrdinalIgnoreCase
        ) -or
        -not $saved.Description.StartsWith(
            $managedShortcutPrefix,
            [StringComparison]::Ordinal
        )
    ) {
        throw "Windows did not save the managed GazeCut shortcut correctly: $Path"
    }
}

function Show-GazeCutInstallDialog {
    param(
        [Parameter(Mandatory)][string]$InstallerPath,
        [Parameter(Mandatory)][hashtable]$InstallParameters
    )

    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [Windows.Forms.Application]::EnableVisualStyles()

    $form = New-Object Windows.Forms.Form
    $form.Text = 'Install GazeCut'
    $form.StartPosition = 'CenterScreen'
    $form.AutoScaleMode = [Windows.Forms.AutoScaleMode]::Font
    $form.Font = New-Object Drawing.Font('Segoe UI', 10)
    $form.ClientSize = New-Object Drawing.Size(640, 480)
    $form.MinimumSize = $form.Size
    $form.MaximizeBox = $false

    $layout = New-Object Windows.Forms.TableLayoutPanel
    $layout.Dock = 'Fill'
    $layout.Padding = New-Object Windows.Forms.Padding(20)
    $layout.ColumnCount = 1
    $layout.RowCount = 6
    for ($row = 0; $row -lt 6; $row++) {
        $style = New-Object Windows.Forms.RowStyle
        $style.SizeType = if ($row -eq 4) { 'Percent' } else { 'AutoSize' }
        $style.Height = if ($row -eq 4) { 100 } else { 0 }
        [void]$layout.RowStyles.Add($style)
    }
    $form.Controls.Add($layout)

    $intro = New-Object Windows.Forms.Label
    $intro.AutoSize = $true
    $intro.Dock = 'Fill'
    $intro.Text = (
        'Install for your Windows account. GazeCut checks the package, keeps older ' +
        'versions, and adds a Start menu shortcut. Your recordings and settings stay in place.'
    )
    $layout.Controls.Add($intro, 0, 0)

    $destinationLabel = New-Object Windows.Forms.Label
    $destinationLabel.AutoSize = $true
    $destinationLabel.Text = 'Application folder (each version has its own subfolder):'
    $destinationLabel.Margin = New-Object Windows.Forms.Padding(3, 16, 3, 3)
    $layout.Controls.Add($destinationLabel, 0, 1)

    $destination = New-Object Windows.Forms.TextBox
    $destination.ReadOnly = $true
    $destination.Dock = 'Fill'
    $destination.AccessibleName = 'Application folder'
    $destination.Text = $InstallParameters.ApplicationsRoot
    $layout.Controls.Add($destination, 0, 2)

    $desktop = New-Object Windows.Forms.CheckBox
    $desktop.AutoSize = $true
    $desktop.Text = 'Also add a &Desktop shortcut'
    $desktop.Checked = -not $InstallParameters.NoDesktopShortcut
    $desktop.Margin = New-Object Windows.Forms.Padding(3, 12, 3, 12)
    $layout.Controls.Add($desktop, 0, 3)

    $status = New-Object Windows.Forms.TextBox
    $status.ReadOnly = $true
    $status.Multiline = $true
    $status.ScrollBars = 'Vertical'
    $status.Dock = 'Fill'
    $status.AccessibleName = 'Installation status and next step'
    $status.Text = (
        'Use a build supplied and approved by the project owner. Windows security ' +
        'checks still apply. Python and developer tools are not needed.' +
        "`r`n`r`nSelect Install when ready, or Cancel to leave without installing."
    )
    $layout.Controls.Add($status, 0, 4)

    $buttons = New-Object Windows.Forms.FlowLayoutPanel
    $buttons.AutoSize = $true
    $buttons.Dock = 'Fill'
    $buttons.FlowDirection = 'RightToLeft'
    $buttons.Margin = New-Object Windows.Forms.Padding(0, 12, 0, 0)
    $layout.Controls.Add($buttons, 0, 5)
    $close = New-Object Windows.Forms.Button
    $close.Text = '&Cancel'
    $close.AutoSize = $true
    $buttons.Controls.Add($close)
    $action = New-Object Windows.Forms.Button
    $action.Text = '&Install'
    $action.AutoSize = $true
    $buttons.Controls.Add($action)
    # Enter/Escape dismiss review; installation and launch require an explicit action.
    $form.AcceptButton = $close
    $form.CancelButton = $close

    $state = @{
        Pipeline = $null
        Pending = $null
        Result = $null
    }
    $timer = New-Object Windows.Forms.Timer
    $timer.Interval = 150
    $close.Add_Click({ $form.Close() })
    $form.Add_FormClosing({
        param($sender, $eventArgs)
        if ($null -ne $state.Pending) { $eventArgs.Cancel = $true }
    })
    $action.Add_Click({
        if ($null -ne $state.Pending) { return }
        if ($null -ne $state.Result) {
            try {
                Start-Process -FilePath $state.Result.StartMenuShortcut -ErrorAction Stop
                $status.Text = (
                    'GazeCut was sent to Windows to open. If no window appears, try the ' +
                    'GazeCut shortcut in Start and note any Windows message. Keep Windows ' +
                    'protection enabled and ask the project owner for a trusted replacement ' +
                    'if this build is blocked.'
                )
            }
            catch {
                $status.Text = (
                    'GazeCut is installed, but Windows could not open the shortcut. ' +
                    'Try GazeCut in Start. If Windows blocks it, keep protection enabled ' +
                    'and ask the project owner for a trusted replacement.'
                )
            }
            return
        }

        $action.Enabled = $false
        $close.Enabled = $false
        $desktop.Enabled = $false
        $status.Text = (
            'Checking and installing GazeCut. This can take a few minutes. ' +
            'Please leave this window open until the result appears.'
        )
        try {
            $parameters = $InstallParameters.Clone()
            $parameters.NoDesktopShortcut = -not $desktop.Checked
            $parameters.PassThru = $true
            $parameters.Confirm = $false
            # Execute the existing script as a command, never as interpolated source.
            # Its ordinary parameterized path owns all validation, writes and shortcuts.
            $state.Pipeline = [PowerShell]::Create()
            [void]$state.Pipeline.AddCommand($InstallerPath).AddParameters($parameters)
            $state.Pending = $state.Pipeline.BeginInvoke()
            $timer.Start()
        }
        catch {
            if ($null -ne $state.Pipeline) { $state.Pipeline.Dispose() }
            $state.Pipeline = $null
            $state.Pending = $null
            $action.Text = '&Retry installation'
            $action.Enabled = $true
            $close.Enabled = $true
            $desktop.Enabled = $true
            $status.Text = (
                'Windows could not start the installer. Close this window and extract the ' +
                'complete approved ZIP to a local folder, then try again. Keep Windows ' +
                'protection enabled; ask the project owner if the script is blocked.'
            )
        }
    })
    $timer.Add_Tick({
        if ($null -eq $state.Pending -or -not $state.Pending.IsCompleted) { return }
        $timer.Stop()
        try {
            $results = @($state.Pipeline.EndInvoke($state.Pending))
            if ($state.Pipeline.HadErrors) {
                throw $state.Pipeline.Streams.Error[0]
            }
            if ($results.Count -ne 1 -or $results[0].Applied -ne $true) {
                throw 'The installer did not confirm a completed installation.'
            }
            $state.Result = $results[0]
            $action.Text = '&Open GazeCut'
            $close.Text = '&Close'
            $status.Text = (
                "Installed GazeCut $($state.Result.Version).`r`n`r`n" +
                'Select Open GazeCut. Next time, choose GazeCut in the Start menu' +
                $(if ($desktop.Checked) { ' or on your Desktop' } else { '' }) +
                ".`r`n`r`nApplication: $($state.Result.ExecutablePath)"
            )
        }
        catch {
            $state.Result = $null
            $action.Text = '&Retry installation'
            $desktop.Enabled = $true
            $detail = $_.Exception.Message
            if ($detail.Length -gt 1600) { $detail = $detail.Substring(0, 1600) }
            $status.Text = (
                "Installation did not finish.`r`n`r`n$detail`r`n`r`n" +
                'Keep Windows protection enabled. For a missing or damaged package, ' +
                'extract the complete approved ZIP again. For a blocked script, ask the ' +
                'project owner for a trusted build. Correct the problem, then select Retry ' +
                'installation. Your recordings and settings have not been removed.'
            )
        }
        finally {
            $state.Pipeline.Dispose()
            $state.Pipeline = $null
            $state.Pending = $null
            $action.Enabled = $true
            $close.Enabled = $true
        }
    })
    try {
        [void]$form.ShowDialog()
    }
    finally {
        $timer.Stop()
        $timer.Dispose()
        if ($null -ne $state.Pipeline) {
            $state.Pipeline.Stop()
            $state.Pipeline.Dispose()
        }
        $form.Dispose()
    }
}

if ($env:OS -ne 'Windows_NT') {
    throw 'The GazeCut Windows package installer can run only on Windows.'
}
# File Explorer supplies no parameters. Explicit operator parameters retain the
# existing noninteractive contract, including -WhatIf, -Confirm and -PassThru.
if ($Interactive -or $PSBoundParameters.Count -eq 0) {
    foreach ($unsupported in @('WhatIf', 'Confirm', 'PassThru', 'ReplaceShortcuts')) {
        if ($PSBoundParameters.ContainsKey($unsupported)) {
            throw "The graphical installer cannot be combined with -$unsupported."
        }
    }
    Show-GazeCutInstallDialog -InstallerPath $PSCommandPath -InstallParameters @{
        PackageRoot = $PackageRoot
        ApplicationsRoot = $ApplicationsRoot
        StartMenuDirectory = $StartMenuDirectory
        DesktopDirectory = $DesktopDirectory
        NoDesktopShortcut = [bool]$NoDesktopShortcut
    }
    return
}
if ([string]::IsNullOrWhiteSpace($ApplicationsRoot)) {
    throw 'The GazeCut applications directory is unavailable.'
}

$package = Get-ValidatedPackage -Root $PackageRoot
$applicationsPath = Get-AbsolutePath -Path $ApplicationsRoot
Assert-GazeCutApplicationsRoot -Path $applicationsPath
if (
    (Test-Path -LiteralPath $applicationsPath) -and
    (((Get-Item -LiteralPath $applicationsPath -Force).Attributes -band
        [IO.FileAttributes]::ReparsePoint) -ne 0)
) {
    throw 'The GazeCut applications directory cannot be a filesystem link.'
}
$installDirectory = Join-Path $applicationsPath $package.InstallId
Assert-DirectChildPath `
    -Parent $applicationsPath `
    -Child $installDirectory `
    -Kind 'The installation directory'
$installedExecutable = Join-Path $installDirectory 'GazeCut.exe'
$startMenuShortcut = Join-Path (Get-AbsolutePath -Path $StartMenuDirectory) 'GazeCut.lnk'
Assert-ShortcutCanBeManaged -Path $startMenuShortcut -ExpectedTarget $installedExecutable

$desktopShortcut = $null
if (-not $NoDesktopShortcut) {
    if ([string]::IsNullOrWhiteSpace($DesktopDirectory)) {
        throw 'The Windows Desktop directory is unavailable. Use -NoDesktopShortcut to continue.'
    }
    $desktopShortcut = Join-Path (Get-AbsolutePath -Path $DesktopDirectory) 'GazeCut.lnk'
    Assert-ShortcutCanBeManaged -Path $desktopShortcut -ExpectedTarget $installedExecutable
}

$installed = $false
$operationApplied = $false
if ($PSCmdlet.ShouldProcess($installDirectory, "Install GazeCut $($package.InstallId)")) {
    New-Item -ItemType Directory -Path $applicationsPath -Force | Out-Null
    if (Test-Path -LiteralPath $installDirectory) {
        if (-not (Test-Path -LiteralPath $installDirectory -PathType Container)) {
            throw 'The versioned GazeCut installation path is not a directory.'
        }
        $existing = Get-ValidatedPackage -Root $installDirectory
        $sourceManifestHash = (Get-FileHash $package.ManifestPath -Algorithm SHA256).Hash
        $installedManifestHash = (Get-FileHash $existing.ManifestPath -Algorithm SHA256).Hash
        if (-not $sourceManifestHash.Equals(
            $installedManifestHash,
            [StringComparison]::OrdinalIgnoreCase
        )) {
            throw (
                'A different GazeCut build already uses this version directory. ' +
                'Uninstall that exact version before installing this build.'
            )
        }
    }
    else {
        $stagingDirectory = Join-Path (
            $applicationsPath
        ) ".installing-$($package.InstallId)-$([Guid]::NewGuid().ToString('N'))"
        Assert-DirectChildPath `
            -Parent $applicationsPath `
            -Child $stagingDirectory `
            -Kind 'The installation staging directory'
        try {
            New-Item -ItemType Directory -Path $stagingDirectory | Out-Null
            Get-ChildItem -LiteralPath $package.Root -Force | ForEach-Object {
                Copy-Item `
                    -LiteralPath $_.FullName `
                    -Destination $stagingDirectory `
                    -Recurse `
                    -Force
            }
            Get-ValidatedPackage -Root $stagingDirectory | Out-Null
            Move-Item -LiteralPath $stagingDirectory -Destination $installDirectory
            $installed = $true
        }
        finally {
            if (Test-Path -LiteralPath $stagingDirectory) {
                Assert-DirectChildPath `
                    -Parent $applicationsPath `
                    -Child $stagingDirectory `
                    -Kind 'The installation staging directory'
                Remove-Item -LiteralPath $stagingDirectory -Recurse -Force
            }
        }
    }

    try {
        Set-ManagedShortcut `
            -Path $startMenuShortcut `
            -Target $installedExecutable `
            -WorkingDirectory $installDirectory `
            -InstallId $package.InstallId
        if ($null -ne $desktopShortcut) {
            Set-ManagedShortcut `
                -Path $desktopShortcut `
                -Target $installedExecutable `
                -WorkingDirectory $installDirectory `
                -InstallId $package.InstallId
        }
    }
    catch {
        if ($installed -and (Test-Path -LiteralPath $installDirectory -PathType Container)) {
            Assert-DirectChildPath `
                -Parent $applicationsPath `
                -Child $installDirectory `
                -Kind 'The installation directory'
            Remove-Item -LiteralPath $installDirectory -Recurse -Force
        }
        throw
    }
    $operationApplied = $true
}

if ($operationApplied) {
    Write-Host "GazeCut $($package.InstallId) installed for the current user."
    Write-Host "Application: $installedExecutable"
    Write-Host 'Older version directories remain available for an intentional rollback.'
}
else {
    Write-Host "GazeCut $($package.InstallId) installation was not changed."
}
if ($PassThru) {
    [pscustomobject]@{
        Version = $package.Version
        SourceCommit = $package.SourceCommit
        InstallId = $package.InstallId
        InstallDirectory = $installDirectory
        ExecutablePath = $installedExecutable
        StartMenuShortcut = $startMenuShortcut
        DesktopShortcut = $desktopShortcut
        Applied = $operationApplied
    }
}
