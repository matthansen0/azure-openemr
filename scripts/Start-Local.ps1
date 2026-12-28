[CmdletBinding()]
param([string]$PackageIndex = 'https://pypi.org/simple')
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path $PSScriptRoot
Push-Location $root
try {
    $runtime = Join-Path $root 'runtime'
    $envFile = Join-Path $runtime '.env'
    $dockerUser = '1000:1000'
    if (!$IsWindows) {
        $uid = & id -u
        if ($LASTEXITCODE) { throw 'Cannot determine the local user ID.' }
        $gid = & id -g
        if ($LASTEXITCODE) { throw 'Cannot determine the local group ID.' }
        $dockerUser = "${uid}:${gid}"
    }
    New-Item -ItemType Directory -Force $runtime | Out-Null
    & docker build --build-arg "PIP_INDEX_URL=$PackageIndex" -t azure-openemr-connector:local (Join-Path $root 'connector')
    if ($LASTEXITCODE) { throw 'Connector build failed.' }
    & docker run --rm --user $dockerUser -v "${runtime}:/config" azure-openemr-connector:local init --local
    if ($LASTEXITCODE) { throw 'Configuration initialization failed.' }
    & docker compose --env-file $envFile up -d --wait --wait-timeout 1200 mysql openemr
    if ($LASTEXITCODE) { throw 'OpenEMR startup failed.' }
    $client = & docker compose --env-file $envFile exec -T --user apache openemr php /integration/openemr.php configure https://openemr
    if ($LASTEXITCODE) { throw 'OpenEMR API configuration failed.' }
    $client -join "`n" | Set-Content (Join-Path $runtime 'client.json')
    & docker compose --env-file $envFile run --rm --no-deps --user $dockerUser connector source-check
    if ($LASTEXITCODE) { throw 'Authenticated source API verification failed.' }
    Write-Output 'Local OpenEMR ready at https://localhost. AHDS synchronization requires the Azure VM managed identity.'
} finally {
    Pop-Location
}
