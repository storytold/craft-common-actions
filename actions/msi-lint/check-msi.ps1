<#
.SYNOPSIS
  Fail when an MSI's custom actions can start a script host, or, with -RequireAllowDowngrades,
  when the MSI blocks downgrades.
.DESCRIPTION
  Reads the tables only (OpenDatabase read-only); nothing in the package runs.
  A script custom action (JScript or VBScript) fails whatever it contains. Any other action's
  program and arguments can come from its Target, from a Property value (type 50, and the command
  lines that type-51 actions and WiX's exec actions pass on), from a File (type 18) or from a
  Binary (type 2), so all of those are searched for a script host.
#>
param(
  [Parameter(Mandatory = $true)] [string] $MsiPath,
  [switch] $RequireAllowDowngrades
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# The script hosts of standards/processes.md rule 1, as a program name or path.
$scriptHost = '(?i)(^|[\\/\s"''])(powershell|pwsh|cmd|wscript|cscript|mshta|rundll32|regsvr32)(\.exe)?($|[\s"''])'
function Read-Rows($Database, [string] $Table, [string[]] $Columns) {
  $tables = $Database.OpenView("SELECT ``Name`` FROM ``_Tables`` WHERE ``Name`` = '$Table'")
  [void]$tables.Execute()
  $present = $null -ne $tables.Fetch()
  [void]$tables.Close()
  if (-not $present) { return }
  $view = $Database.OpenView('SELECT ' + (($Columns | ForEach-Object { "``$_``" }) -join ', ') + " FROM ``$Table``")
  try {
    [void]$view.Execute()
    while ($null -ne ($record = $view.Fetch())) {
      $values = @(for ($i = 1; $i -le $Columns.Count; $i++) {
        $record.GetType().InvokeMember('StringData', 'GetProperty', $null, $record, @($i))
      })
      ,$values
    }
  } finally { [void]$view.Close() }
}
$file = (Resolve-Path -LiteralPath $MsiPath).Path
$name = Split-Path -Leaf $file
$installer = New-Object -ComObject WindowsInstaller.Installer
$database = $installer.OpenDatabase($file, 0)
$problems = @()
$properties = @{}
foreach ($row in @(Read-Rows $database 'Property' @('Property', 'Value'))) { $properties[$row[0]] = $row[1] }
$files = @{}
foreach ($row in @(Read-Rows $database 'File' @('File', 'FileName'))) { $files[$row[0]] = $row[1] }
foreach ($action in @(Read-Rows $database 'CustomAction' @('Action', 'Type', 'Source', 'Target'))) {
  $id, $type, $source, $target = $action
  $base = [int]$type -band 0x7
  $location = [int]$type -band 0x30
  if ($base -in 5, 6) { $problems += "custom action $id is a script (type $type)"; continue }
  $texts = @($target)
  if ($base -eq 2) {
    # Where an executable action's program comes from: a Binary, a File, a directory (the
    # Target is then the whole command line) or a property.
    $texts += switch ($location) {
      0x00 { $source }
      0x10 { $files[$source] }
      0x30 { $properties[$source] }
      default { '' }
    }
  }
  foreach ($text in $texts) {
    if ($text -match $scriptHost) { $problems += "custom action $id starts a script host: $text" }
  }
}
foreach ($property in $properties.Keys) {
  if ($properties[$property] -match $scriptHost) { $problems += "property $property names a script host: $($properties[$property])" }
}
if ($RequireAllowDowngrades) {
  $upgrades = @(Read-Rows $database 'Upgrade' @('ActionProperty'))
  if ($upgrades.Count -eq 0) { $problems += 'no major upgrade, so an older version cannot replace a newer one' }
  if (@($upgrades | Where-Object { $_[0] -eq 'WIX_DOWNGRADE_DETECTED' }).Count) {
    $problems += 'blocks downgrades: set AllowDowngrades="yes" on MajorUpgrade'
  }
}
if ($problems.Count) {
  foreach ($problem in $problems) { Write-Output "::error title=MSI lint::${name}: $problem" }
  throw "$name failed the MSI lint ($($problems.Count) problem(s))."
}
Write-Output "PASS ${name}: no script-host custom action$(if ($RequireAllowDowngrades) { '; allows downgrades' })."
