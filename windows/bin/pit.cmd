@echo off
setlocal
set "pit_script=%~dp0..\..\nixos\modules\apps\p4v\pit.py"
set "search_dir=%CD%"

:FindEnginePython
if exist "%search_dir%\Engine\Binaries\ThirdParty\Python3\Win64\python.exe" (
    "%search_dir%\Engine\Binaries\ThirdParty\Python3\Win64\python.exe" "%pit_script%" %*
    exit /b
)

for %%i in ("%search_dir%\..") do set "parent_dir=%%~fi"

if /i not "%parent_dir%"=="%search_dir%" (
    set "search_dir=%parent_dir%"
    goto :FindEnginePython
)

where py >nul 2>nul

if not errorlevel 1 (
    py -3 "%pit_script%" %*
    exit /b
)

python "%pit_script%" %*
exit /b %errorlevel%
