<#
.SYNOPSIS
  Fail when an MSI's custom actions can start a script host.
.DESCRIPTION
  Reads the tables and Binary streams (OpenDatabase read-only); nothing in the package runs.
  A script custom action (JScript or VBScript) fails whatever it contains. Any other action's
  program and arguments can come from its Target, from a Property value (type 50, and the command
  lines that type-51 actions and WiX's exec actions pass on), from a File name (type 18) or from a
  Binary row (type 2; its name, and its stream's version resource), so all of those are searched
  for a script host, a script file a host would open, or %ComSpec%. A registry, file or directory
  search that finds a script host fails where a custom action runs its result or a Target or
  property value names it; a prerequisite check that only reads it passes.
#>
param(
  [Parameter(Mandatory = $true)] [string] $MsiPath
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# The script hosts of standards/processes.md rule 1 as a name anywhere in a formatted string
# ("[SystemFolder]cmd.exe", "POWERS~1.EXE|powershell.exe"), a script file that starting would
# hand to one, and %ComSpec% (cmd.exe).
$scriptHost = '(?i)(?<![a-z0-9_.-])(powershell|pwsh|cmd|wscript|cscript|mshta|rundll32|regsvr32)(\.exe)?(?![a-z0-9_.-])|\.(bat|cmd|vbs|vbe|js|jse|wsf|ps1|hta)(?![a-z0-9_.])|%comspec'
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
# MSI names are case-sensitive (HOST and Host are two properties); @{} is not.
$properties = [hashtable]::new([StringComparer]::Ordinal)
foreach ($row in @(Read-Rows $database 'Property' @('Property', 'Value'))) { $properties[$row[0]] = $row[1] }
$files = [hashtable]::new([StringComparer]::Ordinal)
foreach ($row in @(Read-Rows $database 'File' @('File', 'FileName'))) { $files[$row[0]] = $row[1] }
# A Binary row's stream is the program a type-2 action runs: export the streams and read each
# one's version resource, which names cmd.exe or powershell.exe whatever the row is called.
$binaryDir = Join-Path ([System.IO.Path]::GetTempPath()) ([System.IO.Path]::GetRandomFileName())
$binaryNames = [hashtable]::new([StringComparer]::Ordinal)
if (@(Read-Rows $database 'Binary' @('Name')).Count) {
  try {
    [void](New-Item -ItemType Directory -Path $binaryDir)
    $database.Export('Binary', $binaryDir, 'Binary.idt')
    foreach ($stream in @(Get-ChildItem -LiteralPath (Join-Path $binaryDir 'Binary') -File -ErrorAction SilentlyContinue)) {
      $info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($stream.FullName)
      # Windows' own exes give OriginalFilename as e.g. RUNDLL32.EXE.MUI.
      $identity = "$($info.OriginalFilename -replace '\.mui$', '') $($info.InternalName)"
      # Exported as <Name>.ibd; keep both spellings so the lookup doesn't depend on that.
      $binaryNames[$stream.Name] = $binaryNames[$stream.BaseName] = $identity
    }
  } finally {
    if (Test-Path -LiteralPath $binaryDir) { Remove-Item -LiteralPath $binaryDir -Recurse -Force }
  }
}
# A property AppSearch fills at run time (WiX's POWERSHELLEXE is one) has no Property row. A
# search that finds a script host counts only where a custom action or property uses its
# result, so a prerequisite check that only reads PowerShell's registry key passes.
$hostSearches = [hashtable]::new([StringComparer]::Ordinal)
foreach ($search in @(Read-Rows $database 'RegLocator' @('Signature_', 'Key', 'Name')) + @(Read-Rows $database 'DrLocator' @('Signature_', 'Path')) + @(Read-Rows $database 'Signature' @('Signature', 'FileName'))) {
  foreach ($text in $search[1..($search.Count - 1)]) {
    if ($text -match $scriptHost) { $hostSearches[$search[0]] = $text }
  }
}
$hostProperties = [hashtable]::new([StringComparer]::Ordinal)
foreach ($row in @(Read-Rows $database 'AppSearch' @('Property', 'Signature_'))) {
  if ($hostSearches.ContainsKey($row[1])) { $hostProperties[$row[0]] = $hostSearches[$row[1]] }
}
function Find-HostProperty([string] $Text) {
  foreach ($found in $hostProperties.GetEnumerator()) {
    if ($Text.Contains("[$($found.Key)]")) { return "[$($found.Key)] (a search finds $($found.Value))" }
  }
}
# [#File] and [!File] format to the file's path at install time: check the file's name instead.
function Expand-FileRefs([string] $Text) {
  [regex]::Replace($Text, '\[[#!]([^\]]+)\]', { param($m) if ($files.ContainsKey($m.Groups[1].Value)) { $files[$m.Groups[1].Value] } else { $m.Value } })
}
foreach ($action in @(Read-Rows $database 'CustomAction' @('Action', 'Type', 'Source', 'Target'))) {
  $id, $type, $source, $target = $action
  $base = [int]$type -band 0x7
  $location = [int]$type -band 0x30
  if ($base -in 5, 6) { $problems += "custom action $id is a script (type $type)"; continue }
  # Type 19 only shows its Target as an error message.
  if ($base -eq 3 -and $location -eq 0x10) { continue }
  $texts = @($target)
  if ($base -eq 2) {
    # Where an executable action's program comes from: a Binary, a File, a directory (the
    # Target is then the whole command line) or a property.
    $texts += switch ($location) {
      0x00 { $source; $binaryNames[$source] }
      0x10 { $files[$source] }
      0x30 { $properties[$source] }
      default { '' }
    }
  }
  if ($base -eq 2 -and $location -eq 0x30 -and $hostProperties.ContainsKey($source)) {
    $problems += "custom action $id starts a script host: [$source] (a search finds $($hostProperties[$source]))"
  }
  foreach ($text in $texts) {
    $expanded = Expand-FileRefs $text
    if ($expanded -match $scriptHost) { $problems += "custom action $id starts a script host: $expanded" }
    if ($found = Find-HostProperty $text) { $problems += "custom action $id starts a script host: $found" }
  }
}
# GetEnumerator, not .Keys: a property named Keys would shadow the key list.
foreach ($property in $properties.GetEnumerator()) {
  $expanded = Expand-FileRefs $property.Value
  if ($expanded -match $scriptHost) { $problems += "property $($property.Key) names a script host: $expanded" }
  if ($found = Find-HostProperty $property.Value) { $problems += "property $($property.Key) names a script host: $found" }
}
if ($problems.Count) {
  foreach ($problem in $problems) { Write-Output "::error title=MSI lint::${name}: $problem" }
  throw "$name failed the MSI lint ($($problems.Count) problem(s))."
}
Write-Output "PASS ${name}: no script-host custom action."
