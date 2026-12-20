"""The Python packages the voice mentor needs, and what to do when one is missing.

They are the ``mentor`` extra of pyproject.toml. The packaged CivMentor.exe
carries them; a source folder gets them from ``uv sync`` (CivMentor.bat runs
it on every start, and the panel's "安装组件" button runs it on request).
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

# (import name, package name, what stops working without it)
VOICE_MODULES: tuple[tuple[str, str, str], ...] = (
    ("sounddevice", "sounddevice", "麦克风和扬声器"),
    ("numpy", "numpy", "声音处理"),
    ("sherpa_onnx", "sherpa-onnx", "本地语音识别"),
    ("edge_tts", "edge-tts", "语音合成"),
    ("miniaudio", "miniaudio", "语音合成"),
    ("openai", "openai", "OpenAI 接口的模型"),
    ("keyring", "keyring", "保存 API key"),
    ("mss", "mss", "游戏截图"),
    ("PIL", "Pillow", "游戏截图"),
)
PACKAGE_OF = {module: package for module, package, _ in VOICE_MODULES}
UV_SYNC_ARGS = ("sync", "--inexact", "--frozen", "--extra", "gui", "--extra", "mentor")


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def missing_modules() -> list[tuple[str, str, str]]:
    """The entries of :data:`VOICE_MODULES` that cannot be imported."""
    return [entry for entry in VOICE_MODULES if not has_module(entry[0])]


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def source_root() -> Path | None:
    """The repository this code runs from (the folder with pyproject.toml), if any."""
    if frozen():
        return None
    root = Path(__file__).resolve().parents[3]
    return root if (root / "pyproject.toml").is_file() else None


def install_hint() -> str:
    if frozen():
        return "程序文件不完整，请重新解压完整的 CivMentor 文件夹"
    return "在“自检”里点“安装组件”，或关掉面板后重新双击 CivMentor.bat"


def explain(exc: BaseException) -> str:
    """An error for the user: a missing package says which one and how to get it."""
    if isinstance(exc, ModuleNotFoundError) and exc.name:
        top = exc.name.split(".")[0]
        return f"缺少 Python 组件 {PACKAGE_OF.get(top, top)}（{install_hint()}）"
    return str(exc)


def install_command() -> tuple[list[str], Path] | None:
    """(``uv sync`` command, folder to run it in), or None when it cannot help here."""
    root = source_root()
    uv = shutil.which("uv")
    if root is None or uv is None:
        return None
    return [uv, *UV_SYNC_ARGS], root


def install(
    progress: Callable[[str, float | None], None],
    *,
    timeout_s: float = 1200.0,
) -> list[str]:
    """Install the missing packages into this program's environment with uv.

    Returns the packages that are still missing afterwards (empty when all
    is well). Raises RuntimeError when uv cannot run here or fails.
    """
    if frozen():
        raise RuntimeError("打包版自带全部组件；缺组件说明文件不完整，请重新解压")
    found = install_command()
    if found is None:
        if source_root() is None:
            raise RuntimeError("找不到源码文件夹（pyproject.toml），没法自动安装")
        raise RuntimeError(
            "没有找到 uv：先装好 uv（https://docs.astral.sh/uv/），再重新双击 CivMentor.bat"
        )
    argv, root = found
    venv = (root / ".venv").resolve()
    if Path(sys.prefix).resolve() != venv:
        raise RuntimeError(
            f"面板不是用 {venv} 里的 Python 启动的；请双击 CivMentor.bat 启动，它会自动安装组件"
        )
    progress("正在用 uv 安装组件（第一次要下载几十 MB）……", None)
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)  # uv syncs the project's own .venv, the one running
    env["NO_COLOR"] = "1"
    proc = subprocess.Popen(
        argv,
        cwd=str(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=0x08000000 if sys.platform == "win32" else 0,  # no console window
    )
    tail: list[str] = []
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.strip()
        if line:
            tail = (tail + [line])[-6:]
            progress(line[:200], None)
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("安装超时") from None
    if code != 0:
        raise RuntimeError("uv 安装失败：" + " / ".join(tail)[-400:])
    importlib.invalidate_caches()
    return [package for _, package, _ in missing_modules()]
