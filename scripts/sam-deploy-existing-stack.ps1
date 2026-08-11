param(
    [switch]$NoConfirm
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$stackName = "LegalParser-master"

Set-Location $repoRoot

sam build --config-file samconfig.toml

$deployArgs = @(
    "deploy",
    "--config-file", "samconfig.toml",
    "--stack-name", $stackName,
    "--region", "us-east-2"
)

if ($NoConfirm) {
    $deployArgs += "--no-confirm-changeset"
}

sam @deployArgs
