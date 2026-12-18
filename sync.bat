@echo off
REM Sync Local Director app code from this folder into a test copy.
REM Usage:  sync.bat
REM         sync.bat "C:\path\to\other\test-copy"
REM Default destination: C:\Director (created if missing)
REM Copies: *.py, static\, default_workflows\, docs\, requirements.txt, start.bat,
REM         README/LICENSE/HTML, .gitignore, sync.bat
REM Never copies: data\, .venv\, .git\, .cursor\, __pycache__, *.pyc (test copy keeps its own config/projects)
REM After a successful sync: stop a Director already running from the dest (if any), then start dest\start.bat.

setlocal EnableExtensions
set "SRC=%~dp0"
if "%SRC:~-1%"=="\" set "SRC=%SRC:~0,-1%"
set "DST=%~1"
if not defined DST set "DST=C:\Director"
if "%DST:~-1%"=="\" set "DST=%DST:~0,-1%"

if not exist "%SRC%\app.py" (
  echo ERROR: Source is not Local Director - missing app.py:
  echo   %SRC%
  goto :fail
)
if not exist "%DST%\" (
  echo Creating destination: %DST%
  mkdir "%DST%" 2>nul
)
if not exist "%DST%\" (
  echo ERROR: Could not create destination folder:
  echo   %DST%
  goto :fail
)

echo.
echo Syncing code
echo   from: %SRC%
echo   to:   %DST%
echo Preserving destination data\ and .venv\
echo.

REM Root app files only (no /MIR — never wipe destination-only folders)
robocopy "%SRC%" "%DST%" ^
  *.py requirements.txt start.bat sync.bat README.md LICENSE .gitignore "Local Director_ How it works.html" ^
  /XF *.pyc /XD data .venv .git .cursor __pycache__ /NFL /NDL /NJH /NJS /NC /NS
call :rc %ERRORLEVEL% "root files" || goto :fail

robocopy "%SRC%\static" "%DST%\static" /E /XD __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS /NC /NS
call :rc %ERRORLEVEL% "static\" || goto :fail

robocopy "%SRC%\default_workflows" "%DST%\default_workflows" /E /XD __pycache__ /NFL /NDL /NJH /NJS /NC /NS
call :rc %ERRORLEVEL% "default_workflows\" || goto :fail

if exist "%SRC%\docs\" (
  robocopy "%SRC%\docs" "%DST%\docs" /E /XD __pycache__ /NFL /NDL /NJH /NJS /NC /NS
  call :rc %ERRORLEVEL% "docs\" || goto :fail
)

REM Drop stale bytecode next to synced Python only (leave data\ alone)
if exist "%DST%\__pycache__\" rd /s /q "%DST%\__pycache__" 2>nul

if not exist "%DST%\start.bat" (
  echo ERROR: Sync finished but start.bat is missing at:
  echo   %DST%\start.bat
  goto :fail
)

echo.
call :restart_dest
echo.
echo Done.
pause
exit /b 0

:fail
pause
exit /b 1

:rc
REM robocopy: 0-7 = success with varying copy counts; 8+ = failure
set "R=%~1"
if %R% GEQ 8 (
  echo ERROR: robocopy failed for %~2 ^(exit %R%^)
  exit /b 1
)
echo   ok  %~2
exit /b 0

:restart_dest
REM Stop python/cmd running this destination copy, then launch start.bat.
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { $ErrorActionPreference='SilentlyContinue'; $dst=[IO.Path]::GetFullPath('%DST%'); $app=Join-Path $dst 'app.py'; $starter=Join-Path $dst 'start.bat'; $ids=@(); Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object { $cl=$_.CommandLine; $name=$_.Name; if ($name -match '^(python|pythonw)\.exe$' -and $cl.IndexOf($app,[StringComparison]::OrdinalIgnoreCase) -ge 0) { $ids += $_.ProcessId } elseif ($name -match '^(python|pythonw)\.exe$' -and $cl.IndexOf($dst,[StringComparison]::OrdinalIgnoreCase) -ge 0 -and $cl -match '(?i)app\.py') { $ids += $_.ProcessId } elseif ($name -eq 'cmd.exe' -and $cl.IndexOf($starter,[StringComparison]::OrdinalIgnoreCase) -ge 0) { $ids += $_.ProcessId } }; $ids=$ids | Select-Object -Unique; if ($ids) { $ids | ForEach-Object { Stop-Process -Id $_ -Force }; Write-Output ('Stopped ' + @($ids).Count + ' process(es) for ' + $dst) } else { Write-Output ('No running Director found at ' + $dst) } }"
if errorlevel 1 (
  echo WARNING: Could not check/stop a running Director at %DST%. Starting anyway.
) else (
  timeout /t 1 /nobreak >nul
)
echo Starting %DST%\start.bat ...
start "" "%DST%\start.bat"
exit /b 0
