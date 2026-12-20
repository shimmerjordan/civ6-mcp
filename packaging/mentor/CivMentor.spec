# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CivMentor.exe, the voice mentor's control panel (one folder build).
# Build with:  powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

ROOT = Path(SPECPATH).resolve().parents[1]
SRC = ROOT / "src"
STATIC = SRC / "civ_mcp" / "mentor" / "gui" / "static"  # the page, its icon and vendor/ (xterm.js)
ICON = STATIC / "icon.ico"

datas = [(str(STATIC), "civ_mcp/mentor/gui/static")]
datas += copy_metadata("keyring")  # keyring finds its Windows backend through entry points
# The agy advisor's terminal: pywinpty's agent and console host sit next to its extension.
datas += collect_data_files("winpty", excludes=["tests/**", "**/*.dll", "**/*.pyi"])
binaries = collect_dynamic_libs("sherpa_onnx")  # onnxruntime.dll and friends next to the extension
binaries += collect_dynamic_libs("winpty")  # winpty.dll, conpty.dll
hiddenimports = collect_submodules("civ_mcp.mentor") + [
    "civ_mcp.server",  # "CivMentor.exe mcp": the civ6 MCP server that agy connects to
    "winpty",
    "winpty.ptyprocess",
    "keyring.backends.Windows",
    "win32timezone",
    "win32job",
    "win32process",
    "win32ui",
    "pythoncom",
    "win32com.client",
]
# Parts of civ6-mcp (evaluation, plotting, publishing, the game launcher's OCR) the app never loads.
# The MCP server itself (mcp, uvicorn, fastapi) is bundled: agy starts it as "CivMentor.exe mcp".
excludes = [
    "matplotlib",
    "pandas",
    "pyarrow",
    "IPython",
    "pytest",
    "inspect_ai",
    "inspect_scout",
    "google.genai",
    "anthropic",
    "lupa",
    "pytesseract",
    "huggingface_hub",
    "mlcroissant",
    "adlfs",
    "fsspec",
]

a = Analysis(
    [str(Path(SPECPATH) / "civmentor_entry.py")],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CivMentor",
    icon=str(ICON),
    console=False,  # a window app: no console; the engine child talks over pipes
    disable_windowed_traceback=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="CivMentor", upx=False)
