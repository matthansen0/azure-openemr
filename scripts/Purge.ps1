[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param([Parameter(Mandatory)][ValidatePattern('^[a-z][a-z0-9-]{2,15}$')][string]$EnvironmentName)
. (Join-Path $PSScriptRoot 'Common.ps1')
$resourceGroup = "rg-$EnvironmentName"
$exists = Invoke-AzJson -Arguments @('group', 'exists', '--name', $resourceGroup)
if (!$exists) {
    Write-Output "Resource group already absent: $resourceGroup"
    return
}
$group = Invoke-AzJson -Arguments @('group', 'show', '--name', $resourceGroup)
if ($group.tags.project -ne 'azure-openemr' -or $group.tags.environment -ne $EnvironmentName -or $group.tags.purpose -ne 'synthetic-data-poc') {
    throw 'Refusing to purge a resource group without matching ownership and POC tags.'
}
if ($PSCmdlet.ShouldProcess($resourceGroup, 'Permanently delete all POC resources, clinical data, disks, logs, network and FHIR service')) {
    $null = Invoke-AzJson -Arguments @('group', 'delete', '--name', $resourceGroup, '--yes')
    if (Invoke-AzJson -Arguments @('group', 'exists', '--name', $resourceGroup)) {
        throw 'Resource group is still present after deletion.'
    }
    Write-Output "Purged $resourceGroup. No Key Vault, backup vault or external app registrations were created."
}
