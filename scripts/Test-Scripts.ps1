$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Common.ps1')

function az {
    $global:LASTEXITCODE = 0
    $script:response | ConvertTo-Json -Depth 10
}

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
