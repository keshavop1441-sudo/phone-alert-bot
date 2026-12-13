$ErrorActionPreference = 'Stop'
$projectDirectory = $PSScriptRoot
$activationScript = Join-Path $projectDirectory '.venv\Scripts\Activate.ps1'
$pythonExecutable = Join-Path $projectDirectory '.venv\Scripts\python.exe'
$logPath = Join-Path $projectDirectory 'phone-alert-bot.log'
$dotenvPath = Join-Path $projectDirectory '.env'

if (-not (Test-Path -LiteralPath $activationScript) -or -not (Test-Path -LiteralPath $pythonExecutable)) {
    'Python virtual environment is missing.' | Add-Content -LiteralPath $logPath -Encoding UTF8
    exit 1
}

Set-Location -LiteralPath $projectDirectory
. $activationScript

# Native stderr is included in the same log. Redact configured secrets even if a
# library unexpectedly includes a request URL or token in an exception.
$secretVarNames = @(
    'TELEGRAM_BOT_TOKEN',
    'NTFY_URL',
    'NTFY_TOKEN',
    'X_BEARER_TOKEN',
    'FINNHUB_API_KEY',
    'LLM_API_KEY',
    'WHATSAPP_ACCESS_TOKEN'
)
$tokensToRedact = @()
foreach ($varName in $secretVarNames) {
    $envVal = [Environment]::GetEnvironmentVariable($varName)
    if ($envVal) {
        $tokensToRedact += $envVal
    }
}
$secretPattern = '^\s*(?:export\s+)?(' + ($secretVarNames -join '|') + ')\s*=\s*(.*?)\s*$'
if (Test-Path -LiteralPath $dotenvPath) {
    foreach ($setting in (Get-Content -LiteralPath $dotenvPath)) {
        if ($setting -match $secretPattern) {
            $rawVal = $Matches[2].Trim()
            if (($rawVal.StartsWith('"') -and $rawVal.EndsWith('"') -and $rawVal.Length -ge 2) -or
                ($rawVal.StartsWith("'") -and $rawVal.EndsWith("'") -and $rawVal.Length -ge 2)) {
                $configuredToken = $rawVal.Substring(1, $rawVal.Length - 2)
            } else {
                $configuredToken = ($rawVal -replace '\s+#.*$', '').Trim()
            }
            if ($configuredToken) {
                $tokensToRedact += $configuredToken
            }
        }
    }
}
$tokensToRedact = @($tokensToRedact | Select-Object -Unique | Sort-Object -Descending { $_.Length })
$ErrorActionPreference = 'Continue'
$previousLauncherId = $env:PHONE_ALERT_LAUNCHER_PID
$env:PHONE_ALERT_LAUNCHER_PID = [string]$PID
try {
    & $pythonExecutable -u (Join-Path $projectDirectory 'bot.py') --loop 2>&1 |
        ForEach-Object {
            $line = [string]$_
            $line = $line -replace 'bot[0-9]+:[A-Za-z0-9_-]+', 'bot[REDACTED]'
            foreach ($token in $tokensToRedact) {
                $line = $line.Replace($token, '[REDACTED]')
            }
            Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
        }
    $botExitCode = $LASTEXITCODE
} finally {
    $env:PHONE_ALERT_LAUNCHER_PID = $previousLauncherId
}
exit $botExitCode
