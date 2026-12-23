Set-Location $PSScriptRoot

# .env faylini o'qib, muhit o'zgaruvchilariga (env) yuklash
if (Test-Path ".env") {
    Get-Content ".env" | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $name, $value = $line.Split("=", 2)
            $value = $value.Trim().Trim('"').Trim("'")
            [System.Environment]::SetEnvironmentVariable($name.Trim(), $value, "Process")
        }
    }
    Write-Host ".env fayli muvaffaqiyatli yuklandi! Terminal IP: $env:HIK_ENTRY_IP" -ForegroundColor Green
} else {
    Write-Host "XATO: .env fayli topilmadi!" -ForegroundColor Red
    exit 1
}

# Virtual environment ni yoqish (agar .venv yoki venv papkasi bo'lsa)
if (Test-Path ".venv\Scripts\Activate.ps1") {
    . .\.venv\Scripts\Activate.ps1
} elseif (Test-Path "venv\Scripts\Activate.ps1") {
    . .\venv\Scripts\Activate.ps1
}

# 1. fr_listener.py ni alohida yangi oynada ishga tushirish
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location '$PWD'; .\start_listener_only.ps1"

# 2. app.py ni shu oynada ishga tushirish
Write-Host "Web-platforma (app.py) ishga tushirilmoqda..." -ForegroundColor Cyan
python run_local.py