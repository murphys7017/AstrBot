[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-f]{40}$')]
    [string]$Commit
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory)]
        [string]$Command,

        [Parameter(Mandatory)]
        [string[]]$Arguments
    )

    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Command failed with exit code $LASTEXITCODE"
    }
}

function Get-ManagedFiles {
    param(
        [Parameter(Mandatory)]
        [string]$Revision
    )

    $files = & git -C $RepoRoot -c core.quotepath=false ls-tree -r --name-only $Revision
    if ($LASTEXITCODE -ne 0) {
        throw "Could not list files at commit $Revision"
    }

    return @(
        $files |
            ForEach-Object { $_.Replace("\", "/") } |
            Where-Object { $_ -and $_ -notmatch '^(data(?:/|$)|\.venv(?:/|$)|DEPLOYED_COMMIT$)' } |
            Sort-Object -Unique
    )
}

function Write-Manifest {
    param(
        [Parameter(Mandatory)]
        [string]$Path,

        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [string[]]$Files
    )

    $content = [string]::Join("`n", $Files)
    [System.IO.File]::WriteAllText(
        $Path,
        $content,
        [System.Text.UTF8Encoding]::new($false)
    )
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Commit = (& git -C $RepoRoot rev-parse --verify --end-of-options "$Commit^{commit}").Trim()
if ($LASTEXITCODE -ne 0 -or $Commit -notmatch '^[0-9a-f]{40}$') {
    throw "Cannot resolve deployment commit."
}

$runnerTemp = $env:RUNNER_TEMP
if ([string]::IsNullOrWhiteSpace($runnerTemp)) {
    $runnerTemp = [System.IO.Path]::GetTempPath()
}

$nonce = [Guid]::NewGuid().ToString("N")
$archivePath = Join-Path $runnerTemp "astrbot-$nonce.tar"
$dashboardArchivePath = Join-Path $runnerTemp "astrbot-dashboard-$nonce.tar"
$manifestPath = Join-Path $runnerTemp "astrbot-$nonce.manifest"
$previousManifestPath = Join-Path $runnerTemp "astrbot-$nonce.previous.manifest"
$keyPath = Join-Path $runnerTemp "astrbot-$nonce.key"
$knownHostsPath = Join-Path $PSScriptRoot "deploy_server_known_hosts"
$remote = "aki@192.168.1.3"
$remoteArchive = "/home/aki/apps/.astrbot-deploy-$nonce.tar"
$remoteDashboardArchive = "/home/aki/apps/.astrbot-dashboard-deploy-$nonce.tar"
$remoteManifest = "/home/aki/apps/.astrbot-deploy-$nonce.manifest"
$remotePreviousManifest = "/home/aki/apps/.astrbot-deploy-$nonce.previous.manifest"
$remoteScript = "/home/aki/apps/.astrbot-deploy-$nonce.sh"
$sshArguments = @(
    "-i", $keyPath,
    "-p", "22",
    "-o", "BatchMode=yes",
    "-o", "IdentitiesOnly=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "UserKnownHostsFile=$knownHostsPath"
)
$scpArguments = @(
    "-i", $keyPath,
    "-P", "22",
    "-o", "BatchMode=yes",
    "-o", "IdentitiesOnly=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "UserKnownHostsFile=$knownHostsPath"
)

try {
    if ([string]::IsNullOrWhiteSpace($env:ASTRBOT_DEPLOY_SSH_KEY)) {
        throw "The ASTRBOT_DEPLOY_SSH_KEY Actions secret is not configured."
    }
    if (-not (Test-Path -LiteralPath $knownHostsPath -PathType Leaf)) {
        throw "Pinned SSH host keys are missing: $knownHostsPath"
    }

    $keyText = $env:ASTRBOT_DEPLOY_SSH_KEY -replace "`r`n", "`n"
    [System.IO.File]::WriteAllText(
        $keyPath,
        $keyText,
        [System.Text.UTF8Encoding]::new($false)
    )
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    & icacls.exe $keyPath /inheritance:r /grant:r "${identity}:(R)" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Could not restrict permissions on the temporary SSH key."
    }

    $previousCommit = (& ssh @sshArguments $remote "if [ -f /home/aki/apps/astrbot/DEPLOYED_COMMIT ]; then cat /home/aki/apps/astrbot/DEPLOYED_COMMIT; fi")
    if ($LASTEXITCODE -ne 0) {
        throw "Could not read the previous AstrBot deployment commit."
    }
    $previousCommit = ($previousCommit | Out-String).Trim()
    $previousFiles = @()
    $buildDashboard = $true

    if ($previousCommit -match '^[0-9a-f]{40}$') {
        & git -C $RepoRoot cat-file -e "$previousCommit^{commit}" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $previousFiles = Get-ManagedFiles -Revision $previousCommit
            $dashboardChanges = & git -C $RepoRoot diff --name-only $previousCommit $Commit -- `
                dashboard `
                astrbot/core/utils/t2i/template/shiki_runtime.iife.js
            if ($LASTEXITCODE -ne 0) {
                throw "Could not compare dashboard sources between deployments."
            }
            $buildDashboard = @($dashboardChanges).Count -gt 0
        } else {
            Write-Warning "Previous deployment commit $previousCommit is absent locally. Dashboard rebuild and stale source-file cleanup will run conservatively."
        }
    }

    if ($buildDashboard) {
        Write-Host "Dashboard sources changed or the previous deployment is unknown. Rebuilding dashboard."
        Invoke-NativeCommand -Command "pnpm" -Arguments @(
            "--dir", "dashboard", "install", "--frozen-lockfile"
        )
        Invoke-NativeCommand -Command "pnpm" -Arguments @(
            "--dir", "dashboard", "run", "build"
        )

        $dashboardIndexPath = Join-Path $RepoRoot "dashboard\dist\index.html"
        if (-not (Test-Path -LiteralPath $dashboardIndexPath -PathType Leaf)) {
            throw "Dashboard build completed without producing dashboard/dist/index.html."
        }

        Invoke-NativeCommand -Command "tar.exe" -Arguments @(
            "-cf", $dashboardArchivePath,
            "-C", (Join-Path $RepoRoot "dashboard"),
            "dist"
        )
    } else {
        Write-Host "Dashboard sources are unchanged. Keeping the deployed dashboard assets."
    }

    Invoke-NativeCommand -Command "git" -Arguments @(
        "-C", $RepoRoot,
        "archive",
        "--format=tar",
        "--output=$archivePath",
        $Commit,
        "--",
        ".",
        ":(exclude)data/**",
        ":(exclude).venv/**",
        ":(exclude)DEPLOYED_COMMIT"
    )

    $currentFiles = Get-ManagedFiles -Revision $Commit
    Write-Manifest -Path $manifestPath -Files $currentFiles
    Write-Manifest -Path $previousManifestPath -Files $previousFiles

    Invoke-NativeCommand -Command "scp" -Arguments ($scpArguments + @(
        $archivePath,
        "${remote}:$remoteArchive"
    ))
    if ($buildDashboard) {
        Invoke-NativeCommand -Command "scp" -Arguments ($scpArguments + @(
            $dashboardArchivePath,
            "${remote}:$remoteDashboardArchive"
        ))
    }
    Invoke-NativeCommand -Command "scp" -Arguments ($scpArguments + @(
        $manifestPath,
        "${remote}:$remoteManifest"
    ))
    Invoke-NativeCommand -Command "scp" -Arguments ($scpArguments + @(
        $previousManifestPath,
        "${remote}:$remotePreviousManifest"
    ))
    Invoke-NativeCommand -Command "scp" -Arguments ($scpArguments + @(
        (Join-Path $PSScriptRoot "deploy_server_remote.sh"),
        "${remote}:$remoteScript"
    ))

    $dashboardArchiveArgument = "''"
    if ($buildDashboard) {
        $dashboardArchiveArgument = "'$remoteDashboardArchive'"
    }
    Invoke-NativeCommand -Command "ssh" -Arguments ($sshArguments + @(
        $remote,
        "bash '$remoteScript' '$remoteArchive' '$remoteManifest' '$remotePreviousManifest' '$Commit' $dashboardArchiveArgument"
    ))

    Write-Host "AstrBot deployment completed for $Commit."
} finally {
    if (Test-Path -LiteralPath $keyPath) {
        $remoteCleanupCommand = "rm -f -- '$remoteArchive' '$remoteDashboardArchive' '$remoteManifest' '$remotePreviousManifest' '$remoteScript'"
        try {
            & ssh @sshArguments $remote $remoteCleanupCommand *> $null
        } catch {
            Write-Verbose "Could not remove any remaining remote temporary deployment files."
        }
    }
    if (Test-Path -LiteralPath $keyPath) {
        Remove-Item -LiteralPath $keyPath -Force
    }
    foreach ($path in @($archivePath, $dashboardArchivePath, $manifestPath, $previousManifestPath)) {
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Force
        }
    }
}
