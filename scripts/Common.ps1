$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Invoke-AzJson {
    param([Parameter(Mandatory)][string[]]$Arguments)
    $result = & az @Arguments --only-show-errors --output json
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed: $($Arguments[0..1] -join ' ')" }
    if ($result) { return ($result -join "`n" | ConvertFrom-Json) }
}

function Invoke-RemoteScript {
    param([string]$ResourceGroup, [string]$VmName, [string]$Script)
    $temp = Join-Path ([System.IO.Path]::GetTempPath()) "$([guid]::NewGuid()).sh"
    try {
        $wrapperStart = @'
#!/bin/sh
set -eu
script_file=$(mktemp /tmp/azure-openemr.XXXXXX)
trap 'rm -f "$script_file"' EXIT
cat > "$script_file" <<'AZURE_OPENEMR_SCRIPT'
'@
        $wrapperEnd = @'
AZURE_OPENEMR_SCRIPT
/bin/bash "$script_file" </dev/null
'@
        $wrapped = "$wrapperStart`n$Script`n$wrapperEnd`n"
        [System.IO.File]::WriteAllText($temp, $wrapped.Replace("`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        $result = Invoke-AzJson -Arguments @(
            'vm', 'run-command', 'invoke', '--resource-group', $ResourceGroup,
            '--name', $VmName, '--command-id', 'RunShellScript', '--scripts', "@$temp"
        )
        $messages = @($result.value | ForEach-Object {
            if ($_.PSObject.Properties['message']) { $_.message }
        }) -join "`n"
        # Run Command's provisioning status alone does not report shell failures.
        if ($messages -notmatch '(?m)^AZURE_OPENEMR_COMMAND_OK\r?$') {
            throw "Remote command failed or output was truncated.`n$messages"
        }
        $messages
    } finally {
        Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
    }
}
