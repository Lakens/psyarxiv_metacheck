# Writes keys.json in this folder, for the extension's downloads, from
#   ELSEVIER_API_KEY     Elsevier's article API (dev.elsevier.com)
#   SPRINGER_OA_API_KEY  Springer Nature's Open Access API (dev.springernature.com)
#   WILEY_TDM_TOKEN      Wiley's text-mining service (PDFs only)
#   UNPAYWALL_EMAIL      the email address Unpaywall asks for with each request
# taken from the Windows environment, or else from the .Renviron files in the
# home folder and in Documents (where R reads them). keys.json is listed in
# the repository's .gitignore, so git never takes it in; leave it out of a
# .zip for a store too. Run again after a key changes, then reload the
# extension.
#   powershell -ExecutionPolicy Bypass -File make_keys.ps1

$names = @{ elsevier = "ELSEVIER_API_KEY"; springer_oa = "SPRINGER_OA_API_KEY"; wiley_tdm = "WILEY_TDM_TOKEN"; unpaywall_email = "UNPAYWALL_EMAIL" }

function Read-Renviron($name) {
  foreach ($f in @("$env:USERPROFILE\.Renviron", "$env:USERPROFILE\Documents\.Renviron")) {
    if (Test-Path $f) {
      foreach ($line in Get-Content $f) {
        if ($line -match "^\s*$name\s*=\s*(.*)$") { return $Matches[1].Trim().Trim('"').Trim("'") }
      }
    }
  }
  return $null
}

$keys = [ordered]@{}
foreach ($k in @("elsevier", "springer_oa", "wiley_tdm", "unpaywall_email")) {
  $n = $names[$k]
  $v = [System.Environment]::GetEnvironmentVariable($n, "User")
  if (-not $v) { $v = [System.Environment]::GetEnvironmentVariable($n, "Process") }
  $from = "the Windows environment"
  if (-not $v) { $v = Read-Renviron $n; $from = ".Renviron" }
  if ($v) { $keys[$k] = $v; Write-Output "$n found in $from" }
  else { Write-Output "$n not found: its downloads will say the key is missing" }
}

$json = ($keys | ConvertTo-Json)
$out = Join-Path $PSScriptRoot "keys.json"
[System.IO.File]::WriteAllText($out, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Output "Wrote $out"
