@echo off
REM Sync Local Director app code from this folder into a test copy.
REM Usage:  sync.bat
REM         sync.bat "C:\path\to\other\test-copy"
REM Default destination: Downloads\local-director-main\local-director-main
REM Copies: *.py, static\, default_workflows\, docs\, requirements.txt, start.bat,
REM         README/LICENSE/HTML, .gitignore, sync.bat
REM Never copies: data\, .venv\, .git\, .cursor\, __pycache__, *.pyc (test copy keeps its own config/projects)

setlocal EnableExtensions
set "SRC=%~dp0"
if "%SRC:~-1%"=="\" set "SRC=%SRC:~0,-1%"
set "DST=%~1"
if not defined DST set "DST=C:\Users\cheyn\Downloads\local-director-main\local-director-main"

if not exist "%SRC%\app.py" (
  echo ERROR: Source is not Local Director - missing app.py:
  echo   %SRC%
  exit /b 1
)
if not exist "%DST%\" (
  echo ERROR: Destination folder not found:
  echo   %DST%
  exit /b 1
)
if not exist "%DST%\app.py" (
  echo ERROR: Destination does not look like Local Director - missing app.py:
  echo   %DST%
  exit /b 1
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
call :rc %ERRORLEVEL% "root files" || exit /b 1

robocopy "%SRC%\static" "%DST%\static" /E /XD __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS /NC /NS
call :rc %ERRORLEVEL% "static\" || exit /b 1

robocopy "%SRC%\default_workflows" "%DST%\default_workflows" /E /XD __pycache__ /NFL /NDL /NJH /NJS /NC /NS
call :rc %ERRORLEVEL% "default_workflows\" || exit /b 1

if exist "%SRC%\docs\" (
  robocopy "%SRC%\docs" "%DST%\docs" /E /XD __pycache__ /NFL /NDL /NJH /NJS /NC /NS
  call :rc %ERRORLEVEL% "docs\" || exit /b 1
)

REM Drop stale bytecode next to synced Python only (leave data\ alone)
if exist "%DST%\__pycache__\" rd /s /q "%DST%\__pycache__" 2>nul

echo.
echo Done. Restart the test copy (start.bat) if it is running.
exit /b 0

:rc
REM robocopy: 0-7 = success with varying copy counts; 8+ = failure
set "R=%~1"
if %R% GEQ 8 (
  echo ERROR: robocopy failed for %~2 ^(exit %R%^)
  exit /b 1
)
echo   ok  %~2
exit /b 0
