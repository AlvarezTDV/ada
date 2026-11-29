# Run ADA at Windows startup without signing in

Use **64-bit Windows PowerShell as an administrator** for setup only. The task
runs `pythonw.exe` under a dedicated local standard account, not as an
administrator. Use a machine-wide Python installation, not one under another
user's profile. Stop any previous ADA server on port 8000 before testing.

## 1. Create the account and protect the installation

Run from the ADA checkout you want to deploy. Use a **new** directory on NTFS;
do not reuse a tree that may already contain explicit or inherited grants.

```powershell
$ErrorActionPreference = 'Stop'
$root = 'C:\ADA'
if (Test-Path -LiteralPath $root) { throw 'Choose a fresh installation path.' }
New-LocalUser -Name ada_svc -Password (Read-Host 'Service account password' -AsSecureString)
$sid = (Get-LocalUser -Name ada_svc).SID.Value
function Set-AdaAcl {
    & icacls.exe @args
    if ($LASTEXITCODE -ne 0) { throw 'ACL update failed. Do not continue.' }
}
New-Item -ItemType Directory -Path $root | Out-Null
Set-AdaAcl $root /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' `
    '*S-1-5-18:(OI)(CI)F' "*${sid}:(OI)(CI)RX"
$app = Join-Path $root 'app'
$data = Join-Path $root 'data'
$secret = Join-Path $root 'secrets.env'
New-Item -ItemType Directory -Path $app,$data | Out-Null
Set-AdaAcl $data /grant:r "*${sid}:(OI)(CI)M"
New-Item -ItemType File -Path $secret | Out-Null
Set-AdaAcl $secret /inheritance:r /grant:r '*S-1-5-32-544:F' '*S-1-5-18:F' "*${sid}:R"
icacls.exe $root
icacls.exe $data
icacls.exe $secret
```

Confirm that only Administrators, SYSTEM and `ada_svc` are listed, and that
`ada_svc` can modify `data` but only read the secrets and read/execute the app.
The Windows owner must be trusted; administrators and SYSTEM retain access by
design. Use an elevated editor to fill the **existing** `secrets.env` in UTF-8
and recheck its ACL after saving. Do not put values in command history.

```dotenv
ADA_TOKEN=replace-with-a-random-token-at-least-32-characters-long
GROQ_API_KEY=replace-with-your-groq-key
```

Omit `GROQ_API_KEY` for local mode. Use one literal `KEY=VALUE` per line; no
quotes or inline comments. `#` on its own comment line is allowed.
`OPENCODE_SERVER_PASSWORD` is reserved for future use. Provision
`ada_svc` with **Log on as a batch job** if Windows policy does not grant it
on registration; check that it is not subject to **Deny log on as a batch job**.

## 2. Install the task

Run `Get-ExecutionPolicy -List` and `Get-ExecutionPolicy` in the elevated
Windows PowerShell session. The effective policy must permit both task scripts.
If it is `Restricted`, stop: elevation does not permit script execution.
Ask your Windows administrator for an approved policy that permits signed
scripts. Do not bypass or lower execution policy to install ADA. Under
`AllSigned`, signing scripts only in the working copy does not include those
signatures in `git archive HEAD`; sign both extracted scripts under
`$app\scripts\windows\` and verify their signatures **after extracting the
archive and before running either script**.

Set `$python` to the absolute path of a trusted, machine-wide Python
executable. Leave the source checkout before running elevated Python commands.
`-I` also keeps the working directory and user site-packages off Python's
import path.

```powershell
$python = 'C:\Program Files\Python313\python.exe' # Replace with your installed path.
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Set the trusted Python path first.' }
$zip = Join-Path $root 'ada-deploy.zip'
git archive --format=zip --output=$zip HEAD
if ($LASTEXITCODE -ne 0) { throw 'Could not export ADA.' }
Expand-Archive -LiteralPath $zip -DestinationPath $app
Set-Location -LiteralPath $app
& $python -I -m venv "$app\.venv"
if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
& "$app\.venv\Scripts\python.exe" -I -m pip install -r "$app\requirements.txt"
if ($LASTEXITCODE -ne 0) { throw 'Could not install dependencies.' }
```

Under `AllSigned`, have a trusted publisher sign both extracted scripts
(`$app\scripts\windows\install_ada_task.ps1` and
`$app\scripts\windows\uninstall_ada_task.ps1`) now, after `Expand-Archive`, and
verify that `Get-AuthenticodeSignature` reports `Valid` for both before running
either script:

```powershell
Get-AuthenticodeSignature -LiteralPath `
    "$app\scripts\windows\install_ada_task.ps1", `
    "$app\scripts\windows\uninstall_ada_task.ps1"
```

Then register the task:

```powershell
& "$app\scripts\windows\install_ada_task.ps1" -ServiceUser ada_svc `
    -Pythonw "$app\.venv\Scripts\pythonw.exe" -AppDir $app -SecretsFile $secret -DataDir $data
```

Enter the account password at the protected prompt. Task Scheduler stores the
credential for non-interactive logon; it is not passed to ADA. Add
`-Provider local` if required. Re-running the installer replaces the same
registration; stop any existing instance before updating, and re-register if
the account password changes. Use `-WhatIf` to validate paths and the account
without registering. The entrypoint's `--help` lists the manual launch options.
Keep the default secure cookies; `--insecure-local-cookies` is only for local
debugging. For browser HTTPS, use the private proxy in the
[mobile setup](MOBILE_TAILSCALE_SETUP.md) or configure the documented TLS pair.

## 3. Verify boot and recovery

1. In Task Scheduler, enable **All Tasks History**. Restart Windows, note the
   time, and leave the sign-in screen untouched for at least two minutes.
2. Sign in as the operator, not as `ada_svc`. Check that task history shows
   its action started **before** you signed in. Run
   `$task = Get-ScheduledTask -TaskName ADA-Server -TaskPath '\'`;
   check `$task.State` is `Running` and `$task.Principal` shows `Password`
   logon and the limited run level for `ada_svc`.
3. Run `Invoke-RestMethod http://127.0.0.1:8000/health` for `status: ok`.
   Use `Get-NetTCPConnection -State Listen -LocalPort 8000` to verify the
   listener is loopback only. In Task Manager, confirm `pythonw.exe` belongs
   to `ada_svc` in a non-interactive session and no console appeared.
4. Read `Get-Content C:\ADA\data\ada_server.log -Tail 50`. The rotating
   handler keeps three backups (`.1` through `.3`, about 5 MB each). To test
   recovery on a test installation, end only ADA's verified `pythonw.exe`
   process (not the scheduler task), then check for a new action start about
   a minute later and repeat the health check. The task allows three retries.

If the task never starts, inspect its history and last result. If no log file
was created, verify the service account can write to `data`. Do not paste
secrets or expose the loopback listener to troubleshoot.

## 4. Uninstall

Check the effective execution policy and script signature as described in
step 2 before running the uninstaller from elevated PowerShell:
`& 'C:\ADA\app\scripts\windows\uninstall_ada_task.ps1'`. It disables, stops,
and removes the registration if present. It leaves the account, secrets, logs,
and database intact so you can back up or retire them separately.
