<#
.SYNOPSIS
  Install-test the FixtureWixUi MSI with placeholder payloads: the app script the reusable
  windows-install-policy workflow runs through its msi-install-test-script input.

.DESCRIPTION
  A made-up app's test-msi.ps1, written the way the apps write theirs: it builds the fixture MSI as
  0.0.1 and 0.0.2 around plain-text stand-ins for the binaries, then, silently and per-machine:
    1. installs 0.0.1 into a folder with spaces (INSTALLFOLDER=...),
    2. upgrades to 0.0.2 without naming a folder: it must stay in that folder (CRAFT_MACHINE_DIR, from
       the InstallDir value 0.0.1 wrote),
    3. uninstalls: the files and the App Paths registration go.
  Needs an elevated shell and WiX v5 (`wix`) with the UI and Util extensions on PATH; scratch files and
  msiexec logs go under the temporary folder. Run by .github/workflows/test-windows-install-policy.yml.
#>
param([string] $Work = (Join-Path ([IO.Path]::GetTempPath()) 'fixturewixui-msi-test'))
$ErrorActionPreference = 'Stop'
trap { Write-Output "FAILED: $_"; exit 1 }
$AppPaths = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\fixturewixui.exe'

function Invoke-Native([string] $What, [scriptblock] $Block) {
  Write-Output "==> $What"
  & $Block
  if ($LASTEXITCODE -ne 0) { throw "$What failed with exit code $LASTEXITCODE" }
}
function Invoke-Msiexec([string] $What, [string[]] $Arguments) {
  $log = Join-Path $Work "$($What -replace '\W', '-').log"
  $p = Start-Process msiexec.exe -ArgumentList ($Arguments + 'ALLUSERS=1', '/qn', '/norestart', '/l*v', "`"$log`"") -PassThru
  if (-not $p.WaitForExit(300000)) { $p.Kill(); throw "msiexec ($What) exceeded five minutes; see $log" }
  if ($p.ExitCode -ne 0) { Get-Content $log -Tail 60; throw "msiexec ($What) exited $($p.ExitCode)" }
  Write-Output "ok $What"
}
function Assert-InstalledIn([string] $Dir) {
  foreach ($exe in 'fixturewixui.exe', 'fixturewixui-cli.exe') {
    if (-not (Test-Path -LiteralPath (Join-Path $Dir $exe))) { throw "$exe is not in $Dir" }
  }
  if (-not (Get-ChildItem -LiteralPath $Dir -File -Recurse -Filter 'readme.txt')) {
    throw "Fixture documentation is missing from $Dir"
  }
  $registered = (Get-ItemProperty -LiteralPath $AppPaths).'(default)'
  $want = Join-Path $Dir 'fixturewixui.exe'
  if ($registered -ne $want) { throw "App Paths points at '$registered', expected '$want'" }
  Write-Output "ok installed in $Dir"
}

Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
$Stage = Join-Path $Work 'stage'
$Docs = Join-Path $Stage 'docs'
[void](New-Item -ItemType Directory -Force -Path $Docs)
# The MSI only copies these; nothing in this test starts them.
foreach ($name in 'fixturewixui.exe', 'fixturewixui-cli.exe') {
  Set-Content -LiteralPath (Join-Path $Stage $name) -Encoding Ascii -Value 'MSI INSTALL TEST STAND-IN'
}
Set-Content -LiteralPath (Join-Path $Docs 'readme.txt') -Encoding Ascii -Value 'MSI install test fixture'
Add-Type -AssemblyName System.Drawing
$bitmaps = @{}
foreach ($spec in @(@('BannerBmp', 493, 58), @('DialogBmp', 493, 312))) {
  $bitmaps[$spec[0]] = Join-Path $Stage "$($spec[0]).bmp"
  $bitmap = [Drawing.Bitmap]::new($spec[1], $spec[2], [Drawing.Imaging.PixelFormat]::Format24bppRgb)
  try { $bitmap.Save($bitmaps[$spec[0]], [Drawing.Imaging.ImageFormat]::Bmp) } finally { $bitmap.Dispose() }
}

$Msi = @{}
foreach ($v in '0.0.1', '0.0.2') {
  $Msi[$v] = Join-Path $Work "fixturewixui-$v.msi"
  Invoke-Native "wix build $v" {
    wix build (Join-Path $PSScriptRoot 'fixturewixui.wxs') -arch x64 -culture en-US `
      -ext WixToolset.UI.wixext -ext WixToolset.Util.wixext -loc (Join-Path $PSScriptRoot 'fixturewixui.en-us.wxl') `
      -d "Version=$v" -d "DisplayVersion=$v-install-test" -d "BinDir=$Stage" -d "DocsDir=$Docs" `
      -d "IconPath=$(Join-Path $PSScriptRoot '..\..\..\fixture.ico')" `
      -d "BannerBmp=$($bitmaps.BannerBmp)" -d "DialogBmp=$($bitmaps.DialogBmp)" -o $Msi[$v]
  }
}

$Custom = Join-Path $env:SystemDrive 'FixtureWixUi Install Test\My Apps'
$Default = Join-Path $env:ProgramFiles 'ArtCraft\FixtureWixUi'
if (Test-Path -LiteralPath $AppPaths) { throw 'FixtureWixUi is already installed here; run this on a clean machine' }

Invoke-Msiexec 'install to a custom folder' @('/i', "`"$($Msi['0.0.1'])`"", "INSTALLFOLDER=`"$Custom`"")
Assert-InstalledIn $Custom
if (Test-Path -LiteralPath $Default) { throw "a custom install also wrote $Default" }

Invoke-Msiexec 'upgrade without a folder' @('/i', "`"$($Msi['0.0.2'])`"")
Assert-InstalledIn $Custom
if (Test-Path -LiteralPath $Default) { throw "the upgrade moved the install to $Default" }

Invoke-Msiexec 'uninstall' @('/x', "`"$($Msi['0.0.2'])`"")
if (Test-Path -LiteralPath $Custom) {
  foreach ($file in Get-ChildItem -LiteralPath $Custom -Recurse -File -Force) {
    if ($file.Name -in 'fixturewixui.exe', 'fixturewixui-cli.exe', 'readme.txt') {
      throw "uninstall left $($file.FullName) behind"
    }
  }
}
if (Test-Path -LiteralPath $AppPaths) { throw 'uninstall left the App Paths registration behind' }
Write-Output 'PASS fixture MSI install, upgrade and uninstall'
