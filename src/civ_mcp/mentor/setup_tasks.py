"""Downloads and installs shared by the CLI and the control panel.

Each task reports progress through a callback ``progress(message, fraction)``
where ``fraction`` is 0..1, or None when the size is unknown.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

from civ_mcp.mentor.config import MentorConfig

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
    bin_dir = cfg.data_dir / "bin"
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
