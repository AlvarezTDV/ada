#Requires -RunAsAdministrator
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.-]{0,19}$')][string]$ServiceUser,
    [Parameter(Mandatory)][string]$Pythonw,
    [Parameter(Mandatory)][string]$AppDir,
    [Parameter(Mandatory)][string]$SecretsFile,
    [Parameter(Mandatory)][string]$DataDir,
    [ValidateSet('groq', 'local')][string]$Provider = 'groq'
)

$ErrorActionPreference = 'Stop'
$taskName = 'ADA-Server'
if ($ServiceUser -in 'SYSTEM', 'Administrator') { throw 'Use a dedicated local standard user.' }
$user = Get-LocalUser -Name $ServiceUser
if (-not $user.Enabled -or $user.SID.Value -match '-(500|501|503|504)$' -or
    (Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object SID -EQ $user.SID)) {
    throw 'ServiceUser must be an enabled, dedicated local standard user.'
}
$account = "$env:COMPUTERNAME\$($user.Name)"

function Resolve-TaskPath([string]$Path, [switch]$Directory) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSProvider.Name -ne 'FileSystem' -or $item.PSIsContainer -ne [bool]$Directory -or
        $item.FullName -notmatch '^[A-Za-z]:\\' -or $item.FullName.Contains('%')) {
        throw 'Specify local filesystem paths without percent signs.'
    }
    $item.FullName
}

$exe = Resolve-TaskPath $Pythonw
if ([IO.Path]::GetFileName($exe) -ine 'pythonw.exe') { throw 'Pythonw must point to pythonw.exe.' }
$root = Resolve-TaskPath $AppDir -Directory
$entry = Resolve-TaskPath (Join-Path $root 'ada_server_main.py')
$secrets = Resolve-TaskPath $SecretsFile
$data = Resolve-TaskPath $DataDir -Directory
$db = Join-Path $data 'ada_state.db'
$log = Join-Path $data 'ada_server.log'
$arguments = '-E -s -B "{0}" --provider {1} --secrets-file "{2}" --state-db "{3}" --log-file "{4}"' -f
    $entry, $Provider, $secrets, $db, $log

if ($PSCmdlet.ShouldProcess("\$taskName", "Register startup task as $account")) {
    $action = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    # Password logon is non-interactive and permits provider network access.
    $password = Read-Host "Password for $account" -AsSecureString
    $credential = [PSCredential]::new($account, $password)
    try {
        Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $action -Trigger $trigger `
            -Settings $settings -User $account -Password ($credential.GetNetworkCredential().Password) `
            -RunLevel Limited -Force | Out-Null
    } finally {
        $password.Dispose()
    }
}
