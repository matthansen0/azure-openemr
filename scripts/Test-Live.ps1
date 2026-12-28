[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^rg-[a-z][a-z0-9-]{2,15}$')][string]$ResourceGroup,
    [Parameter(Mandatory)][ValidatePattern('^[a-z][a-z0-9-]{2,15}-vm$')][string]$VmName
)
. (Join-Path $PSScriptRoot 'Common.ps1')
$script = @'
#!/bin/bash
set -euo pipefail
cd /opt/azure-openemr
export HTTPS_BIND=0.0.0.0
compose=(docker compose --env-file runtime/.env)
"${compose[@]}" exec -T --user apache openemr php /integration/openemr.php seed > runtime/fixture.json
patient_id=$(docker run --rm --entrypoint python -v "$PWD/runtime/fixture.json:/fixture.json:ro" azure-openemr-connector:local -c 'import json; print(json.load(open("/fixture.json"))["patient_id"])')
"${compose[@]}" run --rm --no-deps connector verify --patient-id "$patient_id" --timeout 600
"${compose[@]}" exec -T --user apache openemr php /integration/openemr.php update > runtime/fixture.json
"${compose[@]}" run --rm --no-deps connector verify --patient-id "$patient_id" --family Doe-Updated --pulse 80 --timeout 180
"${compose[@]}" ps
echo AZURE_OPENEMR_COMMAND_OK
'@
$result = Invoke-RemoteScript -ResourceGroup $ResourceGroup -VmName $VmName -Script $script
$runtime = Join-Path (Split-Path $PSScriptRoot) 'runtime'
New-Item -ItemType Directory -Force $runtime | Out-Null
$result | Set-Content (Join-Path $runtime "$ResourceGroup-verification.log")
$result
