from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def transcribe_audio(path: Path, *, timeout_sec: float = 90) -> str:
    """本机有转写命令就用，没有就返回空字符串。失败不抛到飞书主流程。"""
    file_path = Path(path)
    if not file_path.is_file():
        return ""
    whisper = shutil.which("whisper")
    if whisper:
        text = _run_whisper_cli(whisper, file_path, timeout_sec)
        if text:
            return text
    return _faster_whisper(file_path)


def _run_whisper_cli(whisper: str, path: Path, timeout_sec: float) -> str:
    try:
        completed = subprocess.run(
            [whisper, str(path), "--language", "zh", "--task", "transcribe", "--output_format", "txt", "--output_dir", str(path.parent)],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return ""
    sidecar = path.with_suffix(".txt")
    if sidecar.is_file():
        text = sidecar.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            return text
    if completed.returncode != 0:
        return ""
    return (completed.stdout or "").strip()


def _faster_whisper(path: Path) -> str:
    try:
        from faster_whisper import WhisperModel
    except Exception:
        return ""
    try:
        model = WhisperModel("small", device="cpu", compute_type="int8")
        segments, _info = model.transcribe(str(path), language="zh")
        return "".join(segment.text for segment in segments).strip()
    except Exception:
        return ""
