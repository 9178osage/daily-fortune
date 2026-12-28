param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('install', 'update', 'uninstall')]
    [string]$Action,
    [string]$Prefix,
    [switch]$Repair
)

$manager = Join-Path $PSScriptRoot 'manage_install.py'
$arguments = @('-I', '-B', $manager, $Action)
if ($PSBoundParameters.ContainsKey('Prefix')) {
    $normalizedPrefix = $Prefix
    if ($normalizedPrefix -notmatch '^[A-Za-z]:[\\/]*$') {
        $normalizedPrefix = $normalizedPrefix.TrimEnd([char[]]@('\', '/'))
    }
    $arguments += @('--prefix', $normalizedPrefix)
}
if ($Repair) {
    $arguments += '--repair'
}

$versionCheck = 'import sys; raise SystemExit(not sys.version_info >= (3, 11))'
foreach ($name in @('python.exe', 'py.exe')) {
    foreach ($command in @(Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
        $options = @()
        if ($name -eq 'py.exe') {
            $options += '-3'
        }
        & $command.Source @options -I -B -c $versionCheck *> $null
        if ($LASTEXITCODE -eq 0) {
            & $command.Source @options @arguments
            exit $LASTEXITCODE
        }
    }
}

[Console]::Error.WriteLine('Daily Fortune requires Python 3.11 or newer: https://www.python.org/downloads/windows/')
exit 1
