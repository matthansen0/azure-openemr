[CmdletBinding()]
param(
    [ValidatePattern('^[a-z][a-z0-9-]{2,15}$')][string]$EnvironmentName = "emr$((Get-Date).ToUniversalTime().ToString('MMddHHmm'))",
    [string]$Location = 'eastus2',
    [string]$AllowedClientCidr,
    [string]$VmSize = 'Standard_D2s_v5',
    [switch]$SkipE2E
)
. (Join-Path $PSScriptRoot 'Common.ps1')
$root = Split-Path $PSScriptRoot
$resourceGroup = "rg-$EnvironmentName"
$runtime = Join-Path $root 'runtime'
New-Item -ItemType Directory -Force $runtime | Out-Null
$keyPath = Join-Path $runtime "$EnvironmentName-ssh"
$archive = Join-Path ([System.IO.Path]::GetTempPath()) "$EnvironmentName-$([guid]::NewGuid()).tgz"
try {
    $null = Invoke-AzJson -Arguments @('account', 'show')
    if (!$AllowedClientCidr) {
        $address = (Invoke-RestMethod 'https://api.ipify.org').Trim()
        $parsed = [System.Net.IPAddress]::Parse($address)
        if ($parsed.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) { throw 'Specify an IPv4 AllowedClientCidr.' }
        $AllowedClientCidr = "$address/32"
    }
    if ($AllowedClientCidr -notmatch '^(\d{1,3}\.){3}\d{1,3}/(\d|[12]\d|3[0-2])$') { throw 'AllowedClientCidr must be an IPv4 CIDR.' }
    foreach ($provider in @('Microsoft.Compute', 'Microsoft.Network', 'Microsoft.HealthcareApis', 'Microsoft.OperationalInsights', 'Microsoft.Insights')) {
        $null = Invoke-AzJson -Arguments @('provider', 'register', '--namespace', $provider, '--wait')
    }
    if (!(Test-Path "$keyPath.pub")) {
        & ssh-keygen -t rsa -b 3072 -N '' -f $keyPath -q
        if ($LASTEXITCODE -ne 0) { throw 'SSH public key generation failed.' }
    }
    $existing = Invoke-AzJson -Arguments @('group', 'exists', '--name', $resourceGroup)
    if ($existing) {
        $group = Invoke-AzJson -Arguments @('group', 'show', '--name', $resourceGroup)
        if ($group.tags.project -ne 'azure-openemr' -or $group.tags.environment -ne $EnvironmentName -or $group.tags.purpose -ne 'synthetic-data-poc') {
            throw 'Refusing to deploy into an unowned resource group.'
        }
        if ($group.location -ne $Location) { throw 'Use a new EnvironmentName when changing regions.' }
    } else {
        $null = Invoke-AzJson -Arguments @('group', 'create', '--name', $resourceGroup, '--location', $Location,
            '--tags', 'project=azure-openemr', "environment=$EnvironmentName", 'purpose=synthetic-data-poc')
    }
    $deployArguments = @('--resource-group', $resourceGroup, '--name', 'vnext', '--template-file', (Join-Path $root 'infra' 'main.bicep'),
        '--parameters', "environmentName=$EnvironmentName", "allowedClientCidr=$AllowedClientCidr",
        "sshPublicKey=$(Get-Content "$keyPath.pub" -Raw)", "vmSize=$VmSize")
    $null = Invoke-AzJson -Arguments (@('deployment', 'group', 'validate') + $deployArguments)
    $statePath = Join-Path $runtime "$EnvironmentName.json"
    $state = [ordered]@{
        resourceGroup = $resourceGroup; environmentName = $EnvironmentName; location = $Location
        verified = $false
    }
    $state | ConvertTo-Json | Set-Content $statePath
    $deployment = Invoke-AzJson -Arguments (@('deployment', 'group', 'create') + $deployArguments)
    $outputs = $deployment.properties.outputs
    $state['vmName'] = $outputs.vmName.value
    $state['sourceUrl'] = "https://$($outputs.hostname.value)"
    $state['fhirUrl'] = $outputs.fhirUrl.value
    $state | ConvertTo-Json | Set-Content $statePath
    & tar -czf $archive -C $root compose.yaml connector scripts
    if ($LASTEXITCODE -ne 0) { throw 'Packaging local deployment sources failed.' }
    $payload = [Convert]::ToBase64String([IO.File]::ReadAllBytes($archive))
    $state['packageSha256'] = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
    $state | ConvertTo-Json | Set-Content $statePath
    if ($payload.Length -gt 180000) { throw 'Deployment package exceeds the Run Command payload budget.' }
    $script = @"
#!/bin/bash
set -euo pipefail
install -d -m 755 /opt/azure-openemr
printf '%s' '$payload' | base64 -d | tar xz -C /opt/azure-openemr
bash /opt/azure-openemr/scripts/bootstrap.sh '$($outputs.hostname.value)' '$($state.fhirUrl)' > /var/log/azure-openemr-bootstrap.log 2>&1
echo AZURE_OPENEMR_COMMAND_OK
"@
    Invoke-RemoteScript -ResourceGroup $resourceGroup -VmName $state.vmName -Script $script
    if (!$SkipE2E) {
        & (Join-Path $PSScriptRoot 'Test-Live.ps1') -ResourceGroup $resourceGroup -VmName $state.vmName
        $state.verified = $true
        $state['verifiedAt'] = (Get-Date).ToUniversalTime().ToString('o')
        $state | ConvertTo-Json | Set-Content $statePath
    }
    Write-Output "Deployment left running: $($state.sourceUrl)"
    Write-Output "FHIR: $($state.fhirUrl)"
    Write-Output "Purge: pwsh -File scripts/Purge.ps1 -EnvironmentName $EnvironmentName"
} finally {
    Remove-Item -LiteralPath $archive -Force -ErrorAction SilentlyContinue
}
