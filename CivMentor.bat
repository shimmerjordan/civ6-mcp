@echo off
chcp 65001 >nul
rem Civ 6 voice mentor: open the control panel from this source folder (double-click).
rem The packaged version is dist\CivMentor\CivMentor.exe (build: packaging\mentor\build.ps1).
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 goto no_uv
rem Every start: install the Python packages that are missing or changed (about a
rem second when nothing is). --inexact keeps packages installed for other uses,
rem --frozen installs exactly uv.lock and never edits it.
if not exist ".venv\Scripts\pythonw.exe" echo 第一次运行：正在安装 Python 组件，需要几分钟……
uv sync --inexact --frozen --extra gui --extra mentor
if not errorlevel 1 goto run
if not exist ".venv\Scripts\pythonw.exe" goto install_failed
echo 组件更新失败，先用已安装的版本启动；控制面板的“自检”会列出缺少的组件。
timeout /t 5 >nul
goto run

:no_uv
if exist ".venv\Scripts\pythonw.exe" goto run
echo 第一次运行需要 uv 来安装 Python 组件：https://docs.astral.sh/uv/
echo 装好 uv 后再双击本文件。
pause
exit /b 1

:install_failed
echo 安装失败，请把上面的错误信息发给维护者。
pause
exit /b 1

:run
start "" ".venv\Scripts\pythonw.exe" -m civ_mcp.mentor gui
exit /b 0
