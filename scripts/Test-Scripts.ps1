$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Common.ps1')

function az {
    if ($azHandler) { return (& $azHandler @args) }
    $global:LASTEXITCODE = 0
    $script:response | ConvertTo-Json -Depth 10
}

$azHandler = $null
$cases = @(
    @{ value = @(@{ code = 'ProvisioningState/succeeded'; message = "Enable succeeded:`n[stdout]`nAZURE_OPENEMR_COMMAND_OK`n[stderr]`n" }) },
    @{ value = @(@{ code = 'ComponentStatus/StdOut/succeeded'; message = "AZURE_OPENEMR_COMMAND_OK`n" }, @{ code = 'ComponentStatus/StdErr/succeeded' }) }
)
foreach ($case in $cases) {
    $script:response = $case
    $result = Invoke-RemoteScript -ResourceGroup 'test' -VmName 'test' -Script 'true'
    if ($result -notmatch 'AZURE_OPENEMR_COMMAND_OK') { throw 'Expected remote success output.' }
}
$script:response = @{ value = @(@{ code = 'ProvisioningState/succeeded'; message = 'Script exited 1' }) }
$failed = $false
try {
    $null = Invoke-RemoteScript -ResourceGroup 'test' -VmName 'test' -Script 'false'
} catch {
    if ($_.Exception.Message -notmatch 'Remote command failed') { throw }
    $failed = $true
}
if (!$failed) { throw 'A provisioning success without command success must fail.' }
Write-Output 'Deployment script tests passed (combined/split output and shell failure).'

$root = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$scripts = Join-Path $root 'scripts'
$runtime = Join-Path $root 'runtime'
$stateFile = Join-Path $runtime 'emrtest.json'
try {
    New-Item -ItemType Directory -Path $scripts, $runtime -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Common.ps1'), (Join-Path $PSScriptRoot 'Deploy.ps1') -Destination $scripts
    'placeholder public key' | Set-Content (Join-Path $runtime 'emrtest-ssh.pub')
    '{"verified":true,"verifiedAt":"previous deployment"}' | Set-Content $stateFile
    $azHandler = {
        $global:LASTEXITCODE = 0
        switch ("$($args[0]) $($args[1])") {
            'account show' { '{}' }
            'provider register' { '{}' }
            'group exists' { 'true' }
            'group show' { '{"location":"eastus2","tags":{"project":"azure-openemr","environment":"emrtest","purpose":"synthetic-data-poc"}}' }
            'deployment group' {
                if ($args[2] -eq 'validate') { '{}' }
                elseif ($args[2] -eq 'create') { $global:LASTEXITCODE = 1 }
                else { throw "Unexpected Azure deployment command: $($args[2])" }
            }
            default { throw "Unexpected Azure command: $($args[0]) $($args[1])" }
        }
    }
    $failed = $false
    try {
        & (Join-Path $scripts 'Deploy.ps1') -EnvironmentName emrtest -AllowedClientCidr '192.0.2.1/32'
    } catch {
        if ($_.Exception.Message -notmatch 'Azure CLI failed: deployment group') { throw }
        $failed = $true
    }
    $state = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
    if (!$failed -or $state.verified -ne $false -or $state.PSObject.Properties['verifiedAt']) {
        throw 'A failed infrastructure redeployment must invalidate previous verification.'
    }
    Write-Output 'Deployment state test passed (failed infrastructure redeployment invalidates prior verification).'
} finally {
    $azHandler = $null
    $files = @(
        $stateFile, (Join-Path $runtime 'emrtest-ssh.pub'),
        (Join-Path $scripts 'Common.ps1'), (Join-Path $scripts 'Deploy.ps1')
    )
    foreach ($file in $files) {
        if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
    }
    foreach ($directory in @($scripts, $runtime, $root)) {
        if (Test-Path -LiteralPath $directory) { [IO.Directory]::Delete($directory) }
    }
}
$global:LASTEXITCODE = 0
