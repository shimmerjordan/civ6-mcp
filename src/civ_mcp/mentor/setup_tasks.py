"""Downloads and installs shared by the CLI and the control panel.

Everything downloaded lands in the tools folder (``[tools] dir``, by default
``tools`` next to the program): ``sensevoice/`` for the speech-recognition
model, ``qoder/`` for the Qoder CN CLI.

Each task reports progress through a callback ``progress(message, fraction)``
where ``fraction`` is 0..1, or None when the size is unknown.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from civ_mcp.mentor.config import MentorConfig

log = logging.getLogger(__name__)

TOOL_FOLDERS = ("sensevoice", "qoder")

SENSEVOICE_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
SENSEVOICE_FILES = ("model.int8.onnx", "tokens.txt")
HF_HOSTS = ("https://huggingface.co", "https://hf-mirror.com")
PYPI = "https://pypi.org"
QODER_PACKAGE = "qodercn-agent-sdk"

Progress = Callable[[str, "float | None"], None]


def _quiet(message: str, fraction: float | None = None) -> None:
    pass


def download(
    url: str,
    dest: Path,
    *,
    proxy: str = "",
    progress: Progress = _quiet,
    label: str = "",
) -> int:
    """Stream ``url`` to ``dest`` (via a .part file); returns the byte count."""
    import httpx

    label = label or dest.name
    tmp = dest.with_suffix(dest.suffix + ".part")
    done = 0
    with httpx.stream(
        "GET", url, follow_redirects=True, timeout=60.0, proxy=proxy or None
    ) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        last = 0.0
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if now - last > 0.5:
                    last = now
                    if total:
                        progress(
                            f"{label}：{done >> 20} / {total >> 20} MB", done / total
                        )
                    else:
                        progress(f"{label}：{done >> 20} MB", None)
    tmp.replace(dest)
    progress(f"{label}：完成（{done >> 20} MB）", 1.0)
    return done


def download_sensevoice(
    cfg: MentorConfig,
    *,
    target: Path | None = None,
    mirror: str = "",
    proxy: str = "",
    force: bool = False,
    progress: Progress = _quiet,
) -> Path:
    """Fetch the SenseVoice model (~230 MB), trying the official host and then the mirror."""
    target = Path(target) if target else cfg.sensevoice_dir
    target.mkdir(parents=True, exist_ok=True)
    hosts = [mirror] if mirror else list(HF_HOSTS)
    for name in SENSEVOICE_FILES:
        dest = target / name
        if dest.exists() and dest.stat().st_size > 0 and not force:
            progress(f"{name} 已存在，跳过", None)
            continue
        errors: list[str] = []
        for host in hosts:
            url = f"{host.rstrip('/')}/{SENSEVOICE_REPO}/resolve/main/{name}"
            try:
                progress(f"下载 {name}（{host}）", 0.0)
                download(url, dest, proxy=proxy, progress=progress, label=name)
                errors = []
                break
            except Exception as exc:
                errors.append(f"{host}: {exc}")
                progress(f"{host} 下载失败：{exc}", None)
        if errors:
            raise RuntimeError("下载失败（可以换镜像或填代理）：" + "；".join(errors))
    return target


def install_qoder_cli(
    cfg: MentorConfig, *, index: str = "", proxy: str = "", progress: Progress = _quiet
) -> tuple[Path, str]:
    """Extract ``qoderclicn.exe`` from the official SDK wheel on PyPI (sha256 checked).

    Returns (path, version text).
    """
    import httpx

    base = (index or PYPI).rstrip("/")
    progress("查询 PyPI 上的 Qoder CN SDK", None)
    meta = httpx.get(
        f"{base}/pypi/{QODER_PACKAGE}/json",
        timeout=30,
        proxy=proxy or None,
        follow_redirects=True,
    )
    meta.raise_for_status()
    info = meta.json()
    wheels = [f for f in info["urls"] if f["filename"].endswith(".whl")]
    wheels.sort(key=lambda f: "win_amd64" not in f["filename"])
    if not wheels:
        raise RuntimeError(f"PyPI 上没有 {QODER_PACKAGE} 的安装包")
    wheel = wheels[0]
    bin_dir = cfg.qoder_dir
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / "qoderclicn.exe"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / wheel["filename"]
        download(
            wheel["url"],
            path,
            proxy=proxy,
            progress=progress,
            label=f"{QODER_PACKAGE} {info['info']['version']}",
        )
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != wheel["digests"]["sha256"]:
            raise RuntimeError("校验失败（sha256 不一致），已放弃")
        with zipfile.ZipFile(path) as zf:
            members = [
                m
                for m in zf.namelist()
                if m.lower().endswith("_bundled/qoderclicn.exe")
            ]
            if not members:
                raise RuntimeError("安装包里没有 qoderclicn.exe")
            staged = bin_dir / "qoderclicn.exe.new"
            staged.write_bytes(zf.read(members[0]))
            staged.replace(
                target
            )  # fails if a running copy holds the file; the old one then stays
    out = subprocess.run(
        [str(target), "--version"],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=_no_window(),
    )
    version = (out.stdout or out.stderr).strip()[:120]
    progress(f"已安装 {target}（{version}）", 1.0)
    return target, version


def qoder_status(exe: str, workdir: Path, *, timeout: float = 60.0) -> dict:
    """``qoderclicn status -o json`` (takes ~15 s: it starts the whole CLI)."""
    workdir.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(
        [exe, "status", "-o", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(workdir),
        creationflags=_no_window(),
    )
    text = (out.stdout or "").strip()
    try:
        data = json.loads(text[text.index("{") :]) if "{" in text else {}
    except ValueError:
        data = {}
    if not data and out.returncode != 0:
        raise RuntimeError(
            (out.stderr or out.stdout).strip()[:300] or f"exit {out.returncode}"
        )
    return data


def qoder_models(exe: str, workdir: Path, *, timeout: float = 60.0) -> list[str]:
    """Model names from ``qoderclicn --list-models``."""
    workdir.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(
        [exe, "--list-models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(workdir),
        creationflags=_no_window(),
    )
    names = [line.strip() for line in (out.stdout or "").splitlines()]
    return [n for n in names if n and n.upper() != "MODEL" and " " not in n]


def _no_window() -> int:
    import sys

    return 0x08000000 if sys.platform == "win32" else 0


# ---------------------------------------------------------------------------
# The tools folder
# ---------------------------------------------------------------------------


def _has_files(folder: Path) -> bool:
    return folder.is_dir() and any(p.is_file() for p in folder.iterdir())


def _move_folder(src: Path, dst: Path) -> None:
    """Move a folder's files into ``dst`` (another drive works too)."""
    dst.mkdir(parents=True, exist_ok=True)
    for item in list(src.iterdir()):
        target = dst / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(item), str(target))
    try:
        src.rmdir()
    except OSError:
        pass


def migrate_legacy_tools(cfg: MentorConfig) -> list[str]:
    """Move downloads made before the tools folder existed (data folder ``models/`` and
    ``bin/``) into the tools folder. Returns what was moved; a file in use stays put."""
    moved: list[str] = []
    legacy = cfg.legacy_tool_dirs
    if (
        not cfg.stt.sensevoice_dir
        and _has_files(legacy["sensevoice"])
        and not _has_files(cfg.sensevoice_dir)
    ):
        try:
            _move_folder(legacy["sensevoice"], cfg.sensevoice_dir)
            moved.append(f"语音识别模型 → {cfg.sensevoice_dir}")
            try:
                legacy["sensevoice"].parent.rmdir()  # models/ when now empty
            except OSError:
                pass
        except OSError as exc:
            log.warning("could not move the speech model: %s", exc)
    old_qoder = legacy["qoder"] / "qoderclicn.exe"
    new_qoder = cfg.qoder_dir / "qoderclicn.exe"
    if old_qoder.is_file() and not new_qoder.exists():
        try:
            cfg.qoder_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_qoder), str(new_qoder))
            moved.append(f"Qoder 命令行 → {new_qoder}")
            try:
                legacy["qoder"].rmdir()
            except OSError:
                pass
        except OSError as exc:  # a running qoderclicn holds the file
            log.warning("could not move qoderclicn.exe: %s", exc)
    return moved


def tools_summary(cfg: MentorConfig) -> dict[str, Any]:
    """Each tool's folder and size, for the panel."""
    out: dict[str, Any] = {"dir": str(cfg.tools_dir), "items": {}}
    for name, folder in (
        ("sensevoice", cfg.sensevoice_dir),
        ("qoder", cfg.qoder_dir),
    ):
        size = 0
        if folder.is_dir():
            for f in folder.rglob("*"):
                if f.is_file():
                    try:
                        size += f.stat().st_size
                    except OSError:
                        pass
        out["items"][name] = {"path": str(folder), "bytes": size}
    return out


def move_tools(old_dir: Path, new_dir: Path, progress: Progress = _quiet) -> list[str]:
    """Move the tool folders from ``old_dir`` to ``new_dir``."""
    old_dir, new_dir = Path(old_dir), Path(new_dir)
    if not new_dir.is_absolute():
        raise ValueError("请填完整的文件夹路径，例如 D:\\CivMentor\\tools")
    if os.path.normcase(str(old_dir.resolve())) == os.path.normcase(
        str(new_dir.resolve())
    ):
        return []
    if new_dir.resolve().is_relative_to(old_dir.resolve()):
        raise ValueError("新位置不能在原来的工具文件夹里面")
    new_dir.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for name in TOOL_FOLDERS:
        src = old_dir / name
        if not src.is_dir():
            continue
        progress(f"正在移动 {name} ……", None)
        _move_folder(src, new_dir / name)
        moved.append(name)
    try:
        old_dir.rmdir()
    except OSError:
        pass
    return moved


# ---------------------------------------------------------------------------
# Model lists and a test request
# ---------------------------------------------------------------------------


def http_clients(cfg: MentorConfig, keys: dict[str, str]) -> dict[str, Any]:
    """Clients for keys typed into the panel but not saved yet (for list_http_models, test_model)."""
    from civ_mcp.mentor.config import HTTP_KINDS
    from civ_mcp.mentor.llm.openai_backend import make_async_client

    clients: dict[str, Any] = {}
    for name, key in keys.items():
        p = cfg.providers.get(name)
        if p is not None and p.kind in HTTP_KINDS and key:
            clients[name] = make_async_client(
                key, base_url=p.base_url, proxy=p.proxy, headers=p.headers
            )
    return clients


def list_http_models(
    cfg: MentorConfig, provider_name: str, *, api_key: str = ""
) -> list[str]:
    """``GET <base_url>/models`` of an OpenAI-compatible provider."""
    from civ_mcp.mentor.llm.openai_backend import client_for

    if cfg.providers.get(provider_name) is None:
        raise ValueError(f"没有这个接口：{provider_name}")

    async def go() -> list[str]:
        clients = http_clients(cfg, {provider_name: api_key} if api_key else {})
        client = client_for(cfg, provider_name, clients)
        if client is None:
            raise RuntimeError("先填 API key")
        try:
            page = await client.models.list()
            names = [str(getattr(m, "id", "")) for m in getattr(page, "data", page)]
        finally:
            await client.close()
        return sorted({n for n in names if n})

    return asyncio.run(go())


def test_model(
    cfg: MentorConfig,
    provider: str,
    model: str,
    effort: str,
    progress: Progress = _quiet,
    *,
    api_key: str = "",
) -> dict[str, Any]:
    """Send one short question to one model; returns timings and the answer."""
    from civ_mcp.mentor.config import ChainEntry, RoleConfig
    from civ_mcp.mentor.llm.base import ChatMessage
    from civ_mcp.mentor.llm.router import build_router

    if provider not in cfg.providers:
        raise ValueError(f"没有这个接口：{provider}")
    probe = MentorConfig(
        providers=cfg.providers,
        roles={
            "probe": RoleConfig(
                chain=[ChainEntry(provider, model, effort)],
                max_output_tokens=200,
                timeout_s=120.0,
            )
        },
        data_dir=cfg.data_dir,
        tools=cfg.tools,
    )

    async def go() -> dict[str, Any]:
        clients = http_clients(probe, {provider: api_key} if api_key else {})
        router = build_router(probe, "probe", clients=clients)
        if not router.backends:
            raise RuntimeError("；".join(router.unavailable.values()) or "不可用")
        name = router.describe()[0]
        progress(f"正在问 {name} ……", None)
        req = router.request(
            "你是文明6导师。用一句中文回答。",
            [ChatMessage("user", "文明6里学院区域的相邻加成来自哪些地形？")],
        )
        t0 = time.perf_counter()
        first = None
        parts: list[str] = []
        try:
            async for delta in router.stream(req):
                if first is None:
                    first = time.perf_counter() - t0
                parts.append(delta)
        finally:
            await router.aclose()
        return {
            "backend": name,
            "first_s": round(first, 2) if first is not None else None,
            "total_s": round(time.perf_counter() - t0, 2),
            "text": "".join(parts).strip()[:300],
        }

    return asyncio.run(go())
