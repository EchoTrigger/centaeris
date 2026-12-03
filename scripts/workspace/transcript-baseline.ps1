$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repositoryRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Push-Location -LiteralPath $repositoryRoot
try {
    node perf/harness/presentation_delivery.mjs --live-replay
    if ($LASTEXITCODE -ne 0) { throw "Workspace Web transcript baseline failed with exit code $LASTEXITCODE" }
}
finally {
    Pop-Location
}
