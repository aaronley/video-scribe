@echo off
setlocal
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"

set "WORK_ROOT=%~dp0data\work"
set "OUTPUT_ROOT=%~dp0data\output"
if defined VIDEO_SCRIBE_DATA_ROOT set "WORK_ROOT=%VIDEO_SCRIBE_DATA_ROOT%\work"
if defined VIDEO_SCRIBE_DATA_ROOT set "OUTPUT_ROOT=%VIDEO_SCRIBE_DATA_ROOT%\output"

if not exist "%WORK_ROOT%" mkdir "%WORK_ROOT%"
if not exist "%OUTPUT_ROOT%" mkdir "%OUTPUT_ROOT%"

if exist "%~dp0bin" set "PATH=%~dp0bin;%PATH%"

where video-scribe-studio >nul 2>&1
if not errorlevel 1 goto :run_studio

where video-scribe >nul 2>&1
if not errorlevel 1 goto :run_cli

where uv >nul 2>&1
if not errorlevel 1 goto :run_uvx

echo.
echo ============================================================
echo   Video-Scribe Studio - 未检测到运行环境 / Runtime Not Found
echo ============================================================
echo   未找到 video-scribe-studio、video-scribe 或 uv。
echo   Could not find video-scribe-studio, video-scribe, or uv on PATH.
echo.
set "INSTALL_UV="
set /p "INSTALL_UV=是否立即自动安装 uv 并启动? / Install uv automatically and launch? [Y/N]: "
if /i "%INSTALL_UV%"=="Y" goto :install_uv

echo.
echo 已取消。按任意键退出... / Cancelled. Press any key to exit...
pause >nul
endlocal & exit /b 0

:install_uv
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
if errorlevel 1 goto :install_uv_failed

if exist "%USERPROFILE%\.local\bin" set "PATH=%USERPROFILE%\.local\bin;%PATH%"
if exist "%USERPROFILE%\.cargo\bin" set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"

where uv >nul 2>&1
if not errorlevel 1 goto :run_uvx

echo.
echo uv 已安装，但当前窗口未刷新 PATH，请重新双击本脚本启动。
echo uv was installed, please double-click this script again to launch.
pause
endlocal & exit /b 0

:install_uv_failed
echo.
echo [Error] uv 安装失败，请访问 https://docs.astral.sh/uv/ 手动安装。
echo [Error] Failed to install uv. Please install manually from https://docs.astral.sh/uv/
pause
endlocal & exit /b 1

:run_studio
call video-scribe-studio --work-root "%WORK_ROOT%" --output-root "%OUTPUT_ROOT%" %*
set "EXIT_CODE=%errorlevel%"
goto :finish

:run_cli
call video-scribe ui --work-root "%WORK_ROOT%" --output-root "%OUTPUT_ROOT%" %*
set "EXIT_CODE=%errorlevel%"
goto :finish

:run_uvx
call uvx video-scribe ui --work-root "%WORK_ROOT%" --output-root "%OUTPUT_ROOT%" %*
set "EXIT_CODE=%errorlevel%"
goto :finish

:finish
if "%EXIT_CODE%"=="0" goto :done
echo.
echo [Error] Video-Scribe Studio 异常退出 (Exit Code: %EXIT_CODE%)。
echo [Error] Video-Scribe Studio exited with code %EXIT_CODE%.
pause
endlocal & exit /b %EXIT_CODE%

:done
endlocal & exit /b 0
