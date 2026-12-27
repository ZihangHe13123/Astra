"""Exercise the real Windows launcher without accessing services, a GPU or the user's profile."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

POWERSHELL = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell required")
def test_embedding_start_shares_one_fresh_key_without_printing_it(tmp_path):
    assert POWERSHELL
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).parents[1] / "scripts/start-embedding-windows.ps1"
    shutil.copyfile(source, scripts / source.name)
    (tmp_path / "llama-server.exe").touch()
    (tmp_path / "my model.gguf").touch()
    (tmp_path / "child.py").write_text(
        "import os\n"
        "key = os.getenv('LLAMA_API_KEY', '')\n"
        "if not key or key != os.environ['FIXTURE_KEY']: raise SystemExit(1)\n"
        "print('inherited')\n",
        encoding="utf-8",
    )
    probe = tmp_path / "test.ps1"
    probe.write_text(r"""
$ErrorActionPreference = 'Stop'
$env:LOCALAPPDATA = Join-Path $PSScriptRoot 'private profile'
$env:LLAMA_API_KEY = 'previous-context'
$env:ASTRA_EMBEDDING_API_KEY = 'unrelated-client'
$launcher = Join-Path $PSScriptRoot 'scripts/start-embedding-windows.ps1'
$server = Join-Path $PSScriptRoot 'llama-server.exe'
$model = Join-Path $PSScriptRoot 'my model.gguf'
$global:fixtureStarted = @()
$global:fixtureFailStart = $false
$global:fixtureOccupied = $false
function Get-CimInstance { param($ClassName, $Filter) }
function Get-NetTCPConnection { param($LocalPort, $State, $ErrorAction) if ($global:fixtureOccupied) { return 1 } }
# On Windows use the actual DPAPI-backed export. Other hosts only keep a credential in memory.
if ([Environment]::OSVersion.Platform -ne 'Win32NT') {
    function Export-Clixml {
        param($LiteralPath, $InputObject, [switch]$Force)
        $global:fixtureCredential = $InputObject
        [IO.File]::WriteAllText($LiteralPath, 'test double')
    }
    function Import-Clixml { param($LiteralPath) return $global:fixtureCredential }
}
function Start-Process {
    param($FilePath, $ArgumentList, $WindowStyle, [switch]$PassThru, $RedirectStandardOutput, $RedirectStandardError)
    $global:fixtureStarted += $env:LLAMA_API_KEY
    if (!$env:LLAMA_API_KEY -or $env:LLAMA_API_KEY.Length -lt 32) { throw 'missing launch key' }
    if ($ArgumentList -notcontains '--no-slots' -or $ArgumentList -notcontains '--embedding' -or
        $ArgumentList -notcontains '127.0.0.1' -or $ArgumentList -notcontains '8123') { throw 'launch flags' }
    if (($ArgumentList -join ' ').Contains($env:LLAMA_API_KEY) -or $ArgumentList -contains '--api-key') {
        throw 'key in command'
    }
    if ($global:fixtureFailStart) { throw 'fixture start failure' }
    # Exercise real child environment inheritance and the two redirected files.
    $env:FIXTURE_KEY = $env:LLAMA_API_KEY
    try {
        $arg = '"' + (Join-Path $PSScriptRoot 'child.py') + '"'
        $process = Microsoft.PowerShell.Management\Start-Process -FilePath $env:FIXTURE_PYTHON `
            -ArgumentList @('-I', '-S', $arg) -Wait -PassThru `
            -RedirectStandardOutput $RedirectStandardOutput -RedirectStandardError $RedirectStandardError
        if ($process.ExitCode -ne 0 -or [IO.File]::ReadAllText($RedirectStandardOutput).Trim() -ne 'inherited') {
            throw 'child environment'
        }
    } finally { Remove-Item Env:FIXTURE_KEY }
    return [PSCustomObject]@{Id=4123;ProcessName='llama-server'}
}
function Launch {
    & $launcher -Action start -Server $server -Model $model -Port 8123 *>&1 | Out-String
}
function CheckCaller {
    if ($env:LLAMA_API_KEY -ne 'previous-context' -or $env:ASTRA_EMBEDDING_API_KEY -ne 'unrelated-client') {
        throw 'launcher changed caller credentials'
    }
}
foreach ($n in 1,2) {
    $output = Launch
    CheckCaller
    $secret = $global:fixtureStarted[-1]
    if ($output.Contains($secret) -or !$output.Contains('ASTRA_EMBEDDING_API_KEY') -or
        !$output.Contains('server-8123.xml')) { throw 'unsafe instructions' }
    $xml = @(Get-ChildItem $env:LOCALAPPDATA -Recurse -File -Filter '*.xml')
    if ($xml.Count -ne 1 -or $xml[0].Name -notlike '*8123*') { throw 'missing protected handoff' }
    $shared = (Import-Clixml -LiteralPath $xml[0].FullName).GetNetworkCredential().Password
    if ($shared -cne $secret) { throw 'client key mismatch' }
    if ((Get-Content -LiteralPath $xml[0].FullName -Raw).Contains($secret)) { throw 'plaintext handoff' }
    foreach ($log in @(Get-ChildItem (Join-Path $PSScriptRoot '.logs') -File)) {
        if ([IO.File]::ReadAllText($log.FullName).Contains($secret)) { throw 'key in log' }
    }
}
if ($global:fixtureStarted.Count -ne 2 -or $global:fixtureStarted[0] -ceq $global:fixtureStarted[1]) { throw 'expected fresh key' }
$global:fixtureOccupied = $true
try { Launch; throw 'expected refusal' } catch { if ($_.Exception.Message -notlike 'Port * is occupied*') { throw } }
if ($global:fixtureStarted.Count -ne 2) { throw 'started on occupied port' }
CheckCaller
$global:fixtureOccupied = $false
$global:fixtureFailStart = $true
try { Launch; throw 'expected failure' } catch { if ($_.Exception.Message -ne 'fixture start failure') { throw } }
CheckCaller
if (Test-Path -LiteralPath $xml[0].FullName) { throw 'left stale credential on failed launch' }
Remove-Item Env:LLAMA_API_KEY
$global:fixtureFailStart = $false
$null = Launch
if (Test-Path Env:LLAMA_API_KEY) { throw 'key left in parent shell' }
Write-Output 'All launcher checks passed'
""", encoding="utf-8-sig")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=tmp_path, env={**os.environ, "FIXTURE_PYTHON": sys.executable}, capture_output=True, timeout=45,
    )
    # Do not echo child output or generated values into pytest's failure reports.
    code = result.returncode
    verified = result.stdout.strip() == b"All launcher checks passed"
    assert code == 0 and verified


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell required")
def test_embedding_launch_does_not_lose_its_handoff_to_a_concurrent_caller(tmp_path):
    assert POWERSHELL
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).parents[1] / "scripts/start-embedding-windows.ps1"
    shutil.copyfile(source, scripts / source.name)
    exe = tmp_path / "server.exe"
    exe.touch()
    probe = tmp_path / "compete.ps1"
    probe.write_text(r"""
param($Caller, $Action, [int]$Port)
$ErrorActionPreference = 'Stop'
$env:LOCALAPPDATA = $PSScriptRoot
$server = Join-Path $PSScriptRoot 'server.exe'
function Get-CimInstance { param($ClassName, $Filter) }
function Get-NetTCPConnection { param($LocalPort, $State, $ErrorAction) }
function Export-Clixml {
    param($LiteralPath, $InputObject, [switch]$Force)
    # A public test label takes the place of a secret.
    [IO.File]::WriteAllText($LiteralPath, $Caller)
}
function Start-Process {
    if ($Caller -eq 'owner') {
        $deadline = [DateTime]::UtcNow.AddSeconds(30)
        while (!(Test-Path -LiteralPath (Join-Path $PSScriptRoot 'release'))) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'fixture timeout' }
            Start-Sleep -Milliseconds 20
        }
    } elseif ($Port -eq 8123) { throw 'duplicate spawn' }
}
try {
    & (Join-Path $PSScriptRoot 'scripts/start-embedding-windows.ps1') -Action $Action -Port $Port -Server $server -Model $server
} catch {
    if ($_.Exception.Message -like '*busy*') { exit 42 }
    exit 1
}
""", encoding="utf-8-sig")
    command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(probe)]
    handoff = tmp_path / "Astra" / "embedding" / "server-8123.xml"
    with subprocess.Popen(command + ["owner", "start", "8123"], cwd=tmp_path,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as owner:
        try:
            deadline = time.monotonic() + 12
            while not handoff.exists() and time.monotonic() < deadline and owner.poll() is None:
                time.sleep(0.02)
            assert handoff.exists()
            for action, port, expected in [("start", "8123", 42), ("stop", "8123", 42), ("start", "8124", 0)]:
                result = subprocess.run(command + ["second", action, port], cwd=tmp_path, timeout=8,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                assert result.returncode == expected
                assert handoff.read_text() == "owner"
            assert handoff.with_name("server-8124.xml").read_text() == "second"
        finally:
            (tmp_path / "release").touch()
            owner.wait(timeout=8)
        assert owner.returncode == 0
