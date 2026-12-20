# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CivMentor.exe, the voice mentor's control panel (one folder build).
# Build with:  powershell -ExecutionPolicy Bypass -File packaging\mentor\build.ps1
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parents[1]
SRC = ROOT / "src"
STATIC = SRC / "civ_mcp" / "mentor" / "gui" / "static"
ICON = STATIC / "icon.ico"

datas = [(str(STATIC), "civ_mcp/mentor/gui/static")]
datas += copy_metadata("keyring")  # keyring finds its Windows backend through entry points
binaries = collect_dynamic_libs("sherpa_onnx")  # onnxruntime.dll and friends next to the extension
hiddenimports = collect_submodules("civ_mcp.mentor") + [
    "keyring.backends.Windows",
    "win32timezone",
    "win32job",
    "win32process",
    "win32ui",
    "pythoncom",
    "win32com.client",
]
# Parts of civ6-mcp (the MCP server, evaluation, plotting) the mentor never loads.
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
    "fastapi",
    "uvicorn",
    "mcp",
    "lupa",
    "pytesseract",
    "huggingface_hub",
    "mlcroissant",
    "adlfs",
    "fsspec",
    "winpty",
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
