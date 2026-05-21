@echo off
set PYTHON=C:\Users\user\AppData\Local\Programs\Python\Python312\python.exe
set WORKDIR=C:\temperature_system

:: ── Supabase 設定（@ 符號需寫成 %40）────────────────────────────
set DATABASE_URL=postgresql://postgres:[YOUR-PASSWORD]@db.cvhtsiditcjbzdpqqfax.supabase.co:5432/postgres

echo [1/3] Starting Modbus Reader...
start "Modbus Reader" cmd /k "set DATABASE_URL=%DATABASE_URL% && %PYTHON% %WORKDIR%\modbus_reader.py"
timeout /t 5 /nobreak > nul

echo [2/3] Starting Flask Server...
start "Flask Server" cmd /k "set DATABASE_URL=%DATABASE_URL% && %PYTHON% %WORKDIR%\app.py"
timeout /t 5 /nobreak > nul

echo [3/3] Opening browser...
start http://127.0.0.1:5000

echo Done.
pause
