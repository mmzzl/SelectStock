# Installs SelectStock Desktop Assistant for the current Windows user (no admin needed).
# Usage: powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
$ErrorActionPreference = 'Stop'

$src   = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest  = Join-Path $env:LOCALAPPDATA 'SelectStockAssistant'
$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
New-Item -ItemType Directory -Force -Path $dest, $startup | Out-Null

Copy-Item -Force (Join-Path $src 'selectstock-assistant.exe') $dest
if (Test-Path (Join-Path $src 'paper_book_rules.json')) {
    Copy-Item -Force (Join-Path $src 'paper_book_rules.json') $dest
}

$cfgPath = Join-Path $dest 'config.json'
if (-not (Test-Path $cfgPath)) {
    $json = @'
{
  "api_base": "https://www.luro.uno",
  "admin_id": "b6796168ba9f412cbb01d165f11befa9",
  "token": "PASTE_90D_TOKEN_FROM_HOST",
  "console_url": "https://www.luro.uno",
  "llm_url": "",
  "llm_model": "",
  "llm_api_key": "",
  "voice": false,
  "daily": true,
  "expanded": false,
  "topmost": true
}
'@
    # UTF-8 without BOM: Go's json.Unmarshal rejects a BOM.
    [System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding $false))
    Write-Host "Created $cfgPath - paste the token from gen-remote-token.sh before starting."
    Write-Host 'For a cloud LLM, also set llm_url / llm_model / llm_api_key (OpenAI-compatible, e.g. DeepSeek: https://api.deepseek.com/v1/chat/completions, deepseek-chat).'
}

$exe = Join-Path $dest 'selectstock-assistant.exe'
$lnk = Join-Path $startup 'SelectStock Assistant.lnk'
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnk)
$sc.TargetPath = $exe
$sc.WorkingDirectory = $dest
$sc.Description = 'SelectStock desktop assistant'
$sc.Save()
Write-Host "Installed to $dest and added startup shortcut: $lnk"

# Only launch when a real token has been configured.
$cfg = Get-Content -Raw $cfgPath | ConvertFrom-Json
if ($cfg.token -and $cfg.token -ne 'PASTE_90D_TOKEN_FROM_HOST') {
    Start-Process -FilePath $exe -WorkingDirectory $dest
    Write-Host 'Started SelectStock Assistant.'
} else {
    Write-Host 'Token not configured yet; assistant not started. Edit config.json then run the exe.'
}
