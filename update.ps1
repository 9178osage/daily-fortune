[CmdletBinding()]
param([string]$Prefix, [switch]$Repair)

$installArgs = @{
    Action = 'update'
}
if ($PSBoundParameters.ContainsKey('Prefix')) {
    $installArgs.Prefix = $Prefix
}
if ($Repair) {
    $installArgs.Repair = $true
}
& (Join-Path $PSScriptRoot 'scripts\manage_install.ps1') @installArgs
exit $LASTEXITCODE
