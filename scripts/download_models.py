#!/usr/bin/env python3
"""Download local CPU speech models for Orca Voice Companion (parasite).

Models downloaded into `./models/` (git-ignored — never committed to git):
  1. Qwen3-ASR-0.6B (sherpa-onnx Q8 CPU, Apache-2.0)
     Repo: mccma/sherpa-onnx-qwen3-asr-0.6B-q8-2026-12-11
  2. Silero VAD (`silero_vad.onnx`, MIT)
     Source: snakers4/silero-vad (or HF mirror onnx-community/silero-vad)
  3. Smart Turn v3.2 (`smart-turn-v3.2-cpu.onnx`, BSD-2-Clause)
     Repo: pipecat-ai/smart-turn-v3
  4. 3D-Speaker CAM++ Chinese Speaker Verification (`3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`, Apache-2.0)
     Repo: csukuangfj/speaker-embedding-models (or k2-fsa/sherpa-onnx GitHub release)

Examples:
  # Standard download from Hugging Face
  python -B scripts/download_models.py

  # Use hf-mirror.com (recommended for mainland China networks)
  python -B scripts/download_models.py --mirror https://hf-mirror.com

  # Download only Silero VAD & Smart Turn into a custom folder
  python -B scripts/download_models.py --only silero-vad smart-turn --models-dir D:/models

  # Preview download plan without writing files
  python -B scripts/download_models.py --dry-run
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS_DIR = PROJECT_ROOT / "models"
DEFAULT_HF_ENDPOINT = "https://huggingface.co"
HF_MIRROR_URL = "https://hf-mirror.com"

QWEN3_ASR_REPO = "mccma/sherpa-onnx-qwen3-asr-0.6B-q8-2026-12-11"
QWEN3_ASR_DIRNAME = "sherpa-onnx-qwen3-asr-0.6B-q8-2026-12-11"
QWEN3_ASR_FILES: Tuple[str, ...] = (
    "conv_frontend.onnx",
    "encoder.int8.onnx",
    "decoder.int8.onnx",
    "decoder.q8a4g4.onnx.data",
    "tokenizer/merges.txt",
    "tokenizer/tokenizer_config.json",
    "tokenizer/vocab.json",
)

SILERO_VAD_HF_SOURCES: Tuple[Tuple[str, str], ...] = (
    ("onnx-community/silero-vad", "onnx/model.onnx"),
    ("csukuangfj/sherpa-onnx-models", "silero_vad.onnx"),
)
SILERO_VAD_GITHUB_RAW = (
    "https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad/data/silero_vad.onnx"
)

SMART_TURN_REPO = "pipecat-ai/smart-turn-v3"
SMART_TURN_FILE = "smart-turn-v3.2-cpu.onnx"

SPEAKER_ID_REPO = "csukuangfj/speaker-embedding-models"
SPEAKER_ID_FILE = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
SPEAKER_ID_GITHUB_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
)


def _normalize_endpoint(mirror: Optional[str], use_hf_mirror: bool) -> str:
    if mirror:
        return mirror.strip().rstrip("/")
    if use_hf_mirror:
        return HF_MIRROR_URL
    env_ep = (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/")
    return env_ep or DEFAULT_HF_ENDPOINT


def _download_url(url: str, dest: Path, timeout: float = 60.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "orca-voice-companion/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            written = 0
            last_pct = -1
            with tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
                    if total > 0:
                        pct = int(written * 100 / total)
                        if pct >= last_pct + 10 or pct == 100:
                            last_pct = pct
                            print(f"    {dest.name}: {pct}% ({written / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB)")
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _download_hf_file(
    repo_id: str,
    filename: str,
    dest: Path,
    endpoint: str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> bool:
    if dest.is_file() and dest.stat().st_size > 0 and not force:
        print(f"  [SKIP] {dest} (already exists, {dest.stat().st_size / (1024 * 1024):.2f} MB)")
        return True

    url = f"{endpoint}/{repo_id}/resolve/main/{filename}"
    if dry_run:
        print(f"  [DRY-RUN] {url} -> {dest}")
        return True

    print(f"  [GET] {repo_id}/{filename} -> {dest}")
    try:
        from huggingface_hub import hf_hub_download  # type: ignore

        cached = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            endpoint=endpoint,
            force_download=force,
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached, dest)
        return True
    except ImportError:
        pass
    except Exception as exc:
        print(f"    huggingface_hub failed ({exc}); falling back to direct HTTP...")

    _download_url(url, dest)
    return True


def download_qwen3_asr(models_dir: Path, endpoint: str, *, force: bool, dry_run: bool) -> None:
    print("\n[1/3] Qwen3-ASR-0.6B (sherpa-onnx Q8 CPU, Apache-2.0)")
    target_dir = models_dir / QWEN3_ASR_DIRNAME
    for rel in QWEN3_ASR_FILES:
        _download_hf_file(
            QWEN3_ASR_REPO,
            rel,
            target_dir / rel,
            endpoint,
            force=force,
            dry_run=dry_run,
        )


def download_silero_vad(models_dir: Path, endpoint: str, *, force: bool, dry_run: bool) -> None:
    print("\n[2/3] Silero VAD (silero_vad.onnx, MIT)")
    dest = models_dir / "silero_vad.onnx"
    if dest.is_file() and dest.stat().st_size > 0 and not force:
        print(f"  [SKIP] {dest} (already exists, {dest.stat().st_size / (1024 * 1024):.2f} MB)")
        return
    if dry_run:
        print(f"  [DRY-RUN] {endpoint}/{SILERO_VAD_HF_SOURCES[0][0]}/resolve/main/{SILERO_VAD_HF_SOURCES[0][1]} -> {dest}")
        return

    errors: List[str] = []
    for repo_id, fname in SILERO_VAD_HF_SOURCES:
        try:
            _download_hf_file(repo_id, fname, dest, endpoint, force=force, dry_run=False)
            return
        except Exception as exc:
            errors.append(f"{repo_id}/{fname}: {exc}")

    try:
        print(f"  [GET] GitHub fallback {SILERO_VAD_GITHUB_RAW} -> {dest}")
        _download_url(SILERO_VAD_GITHUB_RAW, dest)
        return
    except Exception as exc:
        errors.append(f"github-raw: {exc}")

    raise RuntimeError("Failed to download silero_vad.onnx:\n  - " + "\n  - ".join(errors))


def download_smart_turn(models_dir: Path, endpoint: str, *, force: bool, dry_run: bool) -> None:
    print("\n[3/4] Smart Turn v3.2 (smart-turn-v3.2-cpu.onnx, BSD-2-Clause)")
    dest = models_dir / "smart-turn-v3" / SMART_TURN_FILE
    _download_hf_file(
        SMART_TURN_REPO,
        SMART_TURN_FILE,
        dest,
        endpoint,
        force=force,
        dry_run=dry_run,
    )


def download_speaker_id(models_dir: Path, endpoint: str, *, force: bool, dry_run: bool) -> None:
    print("\n[4/4] 3D-Speaker CAM++ Chinese Speaker Verification (Apache-2.0)")
    dest = models_dir / "speaker-id" / SPEAKER_ID_FILE
    if dest.is_file() and dest.stat().st_size > 0 and not force:
        print(f"  [SKIP] {dest} (already exists, {dest.stat().st_size / (1024 * 1024):.2f} MB)")
        return
    if dry_run:
        print(f"  [DRY-RUN] {endpoint}/{SPEAKER_ID_REPO}/resolve/main/{SPEAKER_ID_FILE} -> {dest}")
        return
    errors: List[str] = []
    try:
        _download_hf_file(SPEAKER_ID_REPO, SPEAKER_ID_FILE, dest, endpoint, force=force, dry_run=False)
        return
    except Exception as exc:
        errors.append(f"{SPEAKER_ID_REPO}/{SPEAKER_ID_FILE}: {exc}")
    try:
        print(f"  [GET] GitHub fallback {SPEAKER_ID_GITHUB_URL} -> {dest}")
        _download_url(SPEAKER_ID_GITHUB_URL, dest)
        return
    except Exception as exc:
        errors.append(f"github-release: {exc}")
    raise RuntimeError("Failed to download 3D-Speaker model:\n  - " + "\n  - ".join(errors))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download local CPU speech models for Orca Voice Companion (parasite)."
    )
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=DEFAULT_MODELS_DIR,
        help=f"Target directory for downloaded models (default: {DEFAULT_MODELS_DIR})",
    )
    parser.add_argument(
        "--mirror",
        type=str,
        default="",
        help="Custom Hugging Face mirror endpoint, e.g. https://hf-mirror.com",
    )
    parser.add_argument(
        "--hf-mirror",
        action="store_true",
        help="Shortcut for --mirror https://hf-mirror.com",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=("all", "qwen3-asr", "silero-vad", "smart-turn", "speaker-id"),
        default=["all"],
        help="Select which model(s) to download (default: all)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if files already exist locally",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned downloads without downloading or writing files",
    )
    args = parser.parse_args(argv)

    endpoint = _normalize_endpoint(args.mirror or None, args.hf_mirror)
    models_dir = args.models_dir.resolve()
    selected = set(args.only)
    if "all" in selected:
        selected = {"qwen3-asr", "silero-vad", "smart-turn", "speaker-id"}

    print(f"Orca Voice Companion Model Downloader")
    print(f"  Target dir : {models_dir}")
    print(f"  HF endpoint: {endpoint}")
    print(f"  Components : {', '.join(sorted(selected))}")

    if "qwen3-asr" in selected:
        download_qwen3_asr(models_dir, endpoint, force=args.force, dry_run=args.dry_run)
    if "silero-vad" in selected:
        download_silero_vad(models_dir, endpoint, force=args.force, dry_run=args.dry_run)
    if "smart-turn" in selected:
        download_smart_turn(models_dir, endpoint, force=args.force, dry_run=args.dry_run)
    if "speaker-id" in selected:
        download_speaker_id(models_dir, endpoint, force=args.force, dry_run=args.dry_run)

    print("\nDone! Model auto-discovery will automatically pick up files under ./models/.")
    print("Note: Local Breeze TTS 2 (`breeze-server.exe` + `.gguf`) is installed separately;")
    print("      place it under %LOCALAPPDATA%\\Programs\\Breeze-TTS-2\\ or set BREEZE_SERVER_EXE.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
