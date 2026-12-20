@echo off
chcp 65001 >nul
rem Civ 6 voice mentor: open the control panel from this source folder (double-click).
rem The packaged version is dist\CivMentor\CivMentor.exe (build: packaging\mentor\build.ps1).
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" goto run
where uv >nul 2>nul
if errorlevel 1 (
  echo 第一次运行需要 uv 来安装 Python 组件：https://docs.astral.sh/uv/
  echo 装好 uv 后再双击本文件。
  pause
  exit /b 1
)
echo 第一次运行：正在安装 Python 组件，需要几分钟……
uv sync --extra gui --extra mentor
if errorlevel 1 (
  echo 安装失败，请把上面的错误信息发给维护者。
  pause
  exit /b 1
)
:run
start "" ".venv\Scripts\pythonw.exe" -m civ_mcp.mentor gui
exit /b 0
