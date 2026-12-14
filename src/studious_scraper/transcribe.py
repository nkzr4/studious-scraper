"""Local video/audio transcription using whisper.cpp (GPU Vulkan/HIP/CUDA) with faster-whisper CPU fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn

from .config import DEFAULT_WHISPER_BACKEND, DEFAULT_WHISPER_LANGUAGE, DEFAULT_WHISPER_MODEL, MODELS_DIR

console = Console()

GGML_MODELS: dict[str, tuple[str, str]] = {
    "large-v3-turbo": (
        "ggml-large-v3-turbo.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin",
    ),
    "large-v3-turbo-q8_0": (
        "ggml-large-v3-turbo-q8_0.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q8_0.bin",
    ),
    "large-v3": (
        "ggml-large-v3.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3.bin",
    ),
    "medium": (
        "ggml-medium.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-medium.bin",
    ),
    "small": (
        "ggml-small.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin",
    ),
}

FASTER_WHISPER_MODEL_MAP: dict[str, str] = {
    "large-v3-turbo": "large-v3-turbo",
    "large-v3-turbo-q8_0": "large-v3-turbo",
    "large-v3": "large-v3",
    "medium": "medium",
    "small": "small",
}

_FASTER_WHISPER_CACHE: dict[str, Any] = {}


@dataclass
class TranscriptionResult:
    """Result of transcribing a local video or audio file."""

    text: str
    backend: str
    model: str
    language: str
    duration_s: float
    elapsed_s: float
    device_info: str = ""


def find_whisper_cpp_binary() -> str | None:
    """Locate the whisper.cpp CLI binary on PATH if installed."""
    for candidate in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def resolve_backend(preferred: str = DEFAULT_WHISPER_BACKEND) -> str:
    """Choose the transcription backend ('whisper-cpp' or 'faster-whisper')."""
    pref = (preferred or "auto").strip().lower()
    if pref == "whisper-cpp":
        if not find_whisper_cpp_binary():
            raise RuntimeError(
                "Backend 'whisper-cpp' requested, but 'whisper-cli' was not found on PATH. "
                "Install whisper.cpp or use '--whisper-backend faster-whisper'."
            )
        return "whisper-cpp"
    if pref == "faster-whisper":
        return "faster-whisper"
    if pref != "auto":
        raise ValueError(f"Invalid Whisper backend '{preferred}'. Use 'auto', 'whisper-cpp', or 'faster-whisper'.")
    return "whisper-cpp" if find_whisper_cpp_binary() else "faster-whisper"


def ensure_ggml_model(model_name: str) -> Path:
    """Download the requested GGML model into MODELS_DIR if not already cached."""
    if model_name not in GGML_MODELS:
        valid = ", ".join(sorted(GGML_MODELS))
        raise ValueError(f"Unknown Whisper model '{model_name}'. Valid options: {valid}")

    filename, url = GGML_MODELS[model_name]
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    target = MODELS_DIR / filename
    if target.exists() and target.stat().st_size > 10_000_000:
        return target

    part_path = target.with_suffix(target.suffix + ".part")
    console.print(f"    [cyan]Downloading Whisper GGML model ({filename})...[/cyan]")

    with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0)) as client:
        with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"Failed to download model {filename}: HTTP {resp.status_code}")
            total = int(resp.headers.get("content-length") or 0) or None
            with Progress(
                TextColumn("    [cyan]{task.description}[/cyan]"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                console=console,
                transient=True,
            ) as progress:
                task_id = progress.add_task(filename, total=total)
                with part_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        fh.write(chunk)
                        progress.update(task_id, advance=len(chunk))

    part_path.replace(target)
    console.print(f"    [green]✓ Model saved to:[/green] {target}")
    return target


def extract_audio_wav(media_path: Path, wav_path: Path) -> float:
    """Extract 16 kHz mono 16-bit PCM WAV from a video/audio file via ffmpeg; returns duration in seconds."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("Binary 'ffmpeg' not found on PATH. Install ffmpeg to transcribe media files.")

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(media_path),
        "-vn",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"ffmpeg failed to extract audio from '{media_path.name}': {err}")

    with wave.open(str(wav_path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 16000
        return frames / float(rate)


def _normalize_for_dedup(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def segments_to_paragraphs(segments: list[tuple[float, float, str]]) -> str:
    """Clean Whisper segments, deduplicate repetition loops, and group into readable paragraphs."""
    cleaned_segments: list[tuple[float, float, str]] = []
    last_norm = ""
    repeat_count = 0

    for start, end, raw_text in segments:
        txt = re.sub(r"\s+", " ", (raw_text or "")).strip()
        if not txt:
            continue
        norm = _normalize_for_dedup(txt)
        if not norm:
            continue
        if norm == last_norm:
            repeat_count += 1
            if repeat_count >= 2:
                continue
        else:
            last_norm = norm
            repeat_count = 0
        cleaned_segments.append((start, end, txt))

    if not cleaned_segments:
        return ""

    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0
    prev_end = cleaned_segments[0][0]

    for start, end, txt in cleaned_segments:
        gap = start - prev_end
        ends_sentence = bool(buf) and buf[-1][-1:] in ".!?"
        if buf and ((gap >= 2.2 and buf_len >= 120) or (buf_len >= 650 and ends_sentence)):
            paragraphs.append(" ".join(buf))
            buf = []
            buf_len = 0

        buf.append(txt)
        buf_len += len(txt) + 1
        prev_end = max(prev_end, end)

    if buf:
        paragraphs.append(" ".join(buf))

    return "\n\n".join(paragraphs)


def _parse_whisper_cpp_json(json_path: Path) -> list[tuple[float, float, str]]:
    data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    entries = data.get("transcription") or []
    segments: list[tuple[float, float, str]] = []
    for seg in entries:
        offsets = seg.get("offsets") or {}
        start = float(offsets.get("from", 0)) / 1000.0
        end = float(offsets.get("to", 0)) / 1000.0
        text = str(seg.get("text") or "")
        if text.strip():
            segments.append((start, end, text))
    return segments


def _transcribe_with_whisper_cpp(
    wav_path: Path,
    *,
    model: str,
    language: str,
    initial_prompt: str,
    duration_s: float,
) -> TranscriptionResult:
    binary = find_whisper_cpp_binary()
    if not binary:
        raise RuntimeError("Binary whisper-cli not found.")

    model_path = ensure_ggml_model(model)
    out_prefix = wav_path.with_suffix("")
    json_out = Path(f"{out_prefix}.json")
    txt_out = Path(f"{out_prefix}.txt")

    threads = min(os.cpu_count() or 4, 8)
    lang_arg = (language or "auto").strip() or "auto"
    cmd = [
        binary,
        "-m",
        str(model_path),
        "-f",
        str(wav_path),
        "-l",
        lang_arg,
        "-t",
        str(threads),
        "-sns",
        "-oj",
        "-otxt",
        "-of",
        str(out_prefix),
    ]
    if initial_prompt.strip():
        cmd.extend(["--prompt", initial_prompt.strip()[:400]])

    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.monotonic() - t0
        if proc.returncode != 0:
            err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-800:]
            raise RuntimeError(f"whisper-cli exited with code {proc.returncode}: {err_tail}")

        device_info = "CPU"
        combined_logs = (proc.stderr or "") + "\n" + (proc.stdout or "")
        for line in combined_logs.splitlines():
            low = line.lower()
            if "vulkan0:" in low or "rocm0:" in low or "hip0:" in low:
                device_info = line.strip()[:120]
                break
            if ("radeon" in low or "geforce" in low or "nvidia" in low) and (
                "vulkan" in low or "hip" in low or "cuda" in low or "mib" in low
            ):
                device_info = line.strip()[:120]
                break
            if "use gpu = 1" in low or "offloaded" in low:
                device_info = "GPU"

        if json_out.exists():
            segments = _parse_whisper_cpp_json(json_out)
            text = segments_to_paragraphs(segments)
        elif txt_out.exists():
            raw_txt = txt_out.read_text(encoding="utf-8", errors="replace").strip()
            text = re.sub(r"\n{3,}", "\n\n", raw_txt)
        else:
            raise RuntimeError("whisper-cli finished without generating output files (.json/.txt).")

        if not text.strip():
            raise RuntimeError("whisper-cli produced an empty transcript.")

        return TranscriptionResult(
            text=text,
            backend="whisper-cpp",
            model=model,
            language=lang_arg,
            duration_s=duration_s,
            elapsed_s=elapsed,
            device_info=device_info,
        )
    finally:
        json_out.unlink(missing_ok=True)
        txt_out.unlink(missing_ok=True)


def _get_faster_whisper_model(model_name: str) -> Any:
    fw_name = FASTER_WHISPER_MODEL_MAP.get(model_name, model_name)
    if fw_name not in _FASTER_WHISPER_CACHE:
        from faster_whisper import WhisperModel

        console.print(f"    [cyan]Loading faster-whisper model ({fw_name}, CPU int8)...[/cyan]")
        _FASTER_WHISPER_CACHE[fw_name] = WhisperModel(
            fw_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=os.cpu_count() or 4,
            download_root=str(MODELS_DIR / "faster-whisper"),
        )
    return _FASTER_WHISPER_CACHE[fw_name]


def _transcribe_with_faster_whisper(
    wav_path: Path,
    *,
    model: str,
    language: str,
    initial_prompt: str,
    duration_s: float,
) -> TranscriptionResult:
    fw_model = _get_faster_whisper_model(model)
    norm_lang = (language or "").strip().lower()
    fw_language = None if norm_lang in {"", "auto"} else norm_lang

    t0 = time.monotonic()
    seg_iter, info = fw_model.transcribe(
        str(wav_path),
        language=fw_language,
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=True,
        initial_prompt=initial_prompt.strip()[:400] or None,
    )
    segments: list[tuple[float, float, str]] = []
    for seg in seg_iter:
        segments.append((float(seg.start), float(seg.end), str(seg.text or "")))
    elapsed = time.monotonic() - t0
    text = segments_to_paragraphs(segments)
    if not text.strip():
        raise RuntimeError("faster-whisper produced an empty transcript.")

    detected_lang = getattr(info, "language", None) or norm_lang or "auto"
    return TranscriptionResult(
        text=text,
        backend="faster-whisper",
        model=FASTER_WHISPER_MODEL_MAP.get(model, model),
        language=str(detected_lang),
        duration_s=duration_s,
        elapsed_s=elapsed,
        device_info="CPU (int8)",
    )


def transcribe_video(
    media_path: Path,
    *,
    model: str = DEFAULT_WHISPER_MODEL,
    backend: str = DEFAULT_WHISPER_BACKEND,
    language: str = DEFAULT_WHISPER_LANGUAGE,
    initial_prompt: str = "",
) -> TranscriptionResult:
    """Extract audio from media_path and transcribe it locally using Whisper."""
    selected_backend = resolve_backend(backend)
    wav_path = media_path.with_suffix(".16k.wav")

    try:
        console.print(f"    [dim]Extracting audio (16 kHz mono) from {media_path.name}...[/dim]")
        duration_s = extract_audio_wav(media_path, wav_path)
        dur_min = duration_s / 60.0
        console.print(
            f"    [cyan]Transcribing locally ({dur_min:.1f} min) via {selected_backend} [{model}]...[/cyan]"
        )

        if selected_backend == "whisper-cpp":
            try:
                result = _transcribe_with_whisper_cpp(
                    wav_path,
                    model=model,
                    language=language,
                    initial_prompt=initial_prompt,
                    duration_s=duration_s,
                )
            except Exception as exc:
                if (backend or "auto").strip().lower() == "auto":
                    console.print(
                        f"    [yellow]⚠ whisper-cpp failed ({exc}). Falling back to faster-whisper (CPU)...[/yellow]"
                    )
                    result = _transcribe_with_faster_whisper(
                        wav_path,
                        model=model,
                        language=language,
                        initial_prompt=initial_prompt,
                        duration_s=duration_s,
                    )
                else:
                    raise
        else:
            result = _transcribe_with_faster_whisper(
                wav_path,
                model=model,
                language=language,
                initial_prompt=initial_prompt,
                duration_s=duration_s,
            )

        rtf = (result.duration_s / result.elapsed_s) if result.elapsed_s > 0 else 0.0
        console.print(
            f"    [green]✓ Local transcription completed in {result.elapsed_s:.1f}s "
            f"({rtf:.1f}x real-time, {result.backend}: {result.device_info})[/green]"
        )
        return result
    finally:
        wav_path.unlink(missing_ok=True)
