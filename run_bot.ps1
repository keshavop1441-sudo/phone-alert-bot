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

# Native stderr is included in the same log. Redact Bot API tokens even if a
# library unexpectedly includes a request URL in an exception.
$tokensToRedact = @()
if ($env:TELEGRAM_BOT_TOKEN) {
    $tokensToRedact += $env:TELEGRAM_BOT_TOKEN
}
if (Test-Path -LiteralPath $dotenvPath) {
    foreach ($setting in (Get-Content -LiteralPath $dotenvPath)) {
        if ($setting -match '^\s*(?:export\s+)?TELEGRAM_BOT_TOKEN\s*=\s*(.*?)\s*$') {
            $configuredToken = $Matches[1].Trim().Trim([char[]]@('"', "'"))
            if ($configuredToken) {
                $tokensToRedact += $configuredToken
            }
        }
    }
}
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
