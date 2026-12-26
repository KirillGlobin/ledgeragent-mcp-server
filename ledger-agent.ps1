param(
    [ValidateSet('serve','check','configure')][string]$Action = 'serve',
    [string]$ProfileDir = (Join-Path $env:LOCALAPPDATA 'LedgerAgent')
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$settingsPath = Join-Path $ProfileDir 'settings.json'
$credentialPath = Join-Path $ProfileDir 'credential.clixml'

if ($Action -eq 'configure') {
    $null = New-Item -ItemType Directory -Force -Path $ProfileDir
    if (!(Test-Path -LiteralPath $settingsPath)) {
        Copy-Item -LiteralPath (Join-Path $root 'settings.example.json') -Destination $settingsPath
    }
    $credential = Get-Credential -Message 'Enter the dedicated 1C account for LedgerAgent'
    if (!$credential -or !$credential.UserName -or !$credential.Password.Length) { throw 'Enter a 1C user and password.' }
    $credential | Export-Clixml -LiteralPath $credentialPath
    Write-Output "Edit the publication address in $settingsPath. The credentials are stored for your Windows user."
    exit 0
}

$python = Join-Path $root '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Install connector dependencies in .venv first.' }
if (!(Test-Path -LiteralPath $settingsPath -PathType Leaf) -or !(Test-Path -LiteralPath $credentialPath -PathType Leaf)) {
    throw 'Set up the profile with ledger-agent.ps1 -Action configure.'
}
$settings = Get-Content -LiteralPath $settingsPath -Encoding UTF8 -Raw | ConvertFrom-Json
$credential = Import-Clixml -LiteralPath $credentialPath
if ($credential -isnot [System.Management.Automation.PSCredential] -or !$credential.Password.Length) {
    throw 'Configure the account as the Windows user who runs the agent.'
}

function ProfileFolder([string]$Value, [string]$Default) {
    if (!$Value) { $Value = $Default }
    if (![IO.Path]::IsPathRooted($Value)) { $Value = Join-Path $ProfileDir $Value }
    $directory = New-Item -ItemType Directory -Force -Path $Value
    return $directory.FullName
}

$env:LEDGER_BASE_URL = $settings.base_url
$env:LEDGER_USER = $credential.UserName
$env:LEDGER_PASSWORD = $credential.GetNetworkCredential().Password
$env:LEDGER_OUTPUT_DIR = ProfileFolder $settings.output_dir 'output'
$env:LEDGER_BANK_INPUT_DIR = ProfileFolder $settings.bank_input_dir 'inbox-bank'
$env:LEDGER_ENS_INPUT_DIR = ProfileFolder $settings.ens_input_dir 'inbox-ens'
$env:LEDGER_HTTP_TIMEOUT_SECONDS = $settings.http_timeout_seconds
$env:LEDGER_CHROMIUM_PATH = $settings.chromium_path
$env:LEDGER_VAT_CONTROL_CLIENT = $settings.vat_control_client
$env:PYTHONUTF8 = '1'
$server = Join-Path $root 'connector/server.py'
try {
    if ($Action -eq 'check') {
        & $python -B (Join-Path $root 'check_connection.py') --server $server
    } else {
        & $python -B $server
    }
    $exitCode = $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath Env:LEDGER_PASSWORD -ErrorAction SilentlyContinue
}
exit $exitCode
