#!/usr/bin/env python3
"""
auto-video-remake 纯净人声剥离脚本（GitHub 便携版，自动去除 BGM 与杂音，截取 ≤15 秒人声）
"""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PREFERRED_MODEL = "Kim_Vocal_2.onnx"


def resolve_model_dir() -> Path:
    env_dir = os.environ.get("WP_VOCAL_MODELS_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return Path.home() / ".auto-video-remake" / "vocal_models"


def run_cmd(cmd, check=True):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=check)


def ensure_audio_separator() -> bool:
    try:
        import audio_separator  # noqa: F401
        return True
    except ImportError:
        print("[INFO] 首次使用纯净人声剥离，正在自动安装轻量库 audio-separator...", flush=True)
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "audio-separator"], check=True, timeout=240)
            import audio_separator  # noqa: F401
            print("[OK] audio-separator 安装完成", flush=True)
            return True
        except Exception as e:
            print(f"[WARN] audio-separator 自动安装失败，回退 ffmpeg 抽轨兜底: {e}", flush=True)
            return False


def separate_vocals(wav_path: Path, work_dir: Path) -> Path:
    from audio_separator.separator import Separator

    model_dir = resolve_model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)
    sep = Separator(
        output_dir=str(work_dir),
        output_format="WAV",
        model_file_dir=str(model_dir),
        output_single_stem="Vocals",
    )
    sep.load_model(model_filename=PREFERRED_MODEL)
    out_files = sep.separate(str(wav_path))
    if not out_files:
        raise RuntimeError("audio-separator 未输出人声文件")
    out_path = Path(out_files[0])
    return out_path if out_path.is_absolute() else (work_dir / out_path)


def trim_clean_speech(src_wav: Path, dst_mp3: Path, max_sec: int = 15) -> None:
    dst_mp3.parent.mkdir(parents=True, exist_ok=True)
    af = "silenceremove=start_periods=1:start_duration=0.15:start_threshold=-42dB,highpass=f=80,lowpass=f=12000"
    res = run_cmd(
        ["ffmpeg", "-y", "-i", str(src_wav), "-af", af, "-t", str(max_sec), "-ac", "1", "-ar", "44100", "-b:a", "192k", str(dst_mp3)],
        check=False,
    )
    if res.returncode != 0 or not dst_mp3.exists() or dst_mp3.stat().st_size < 4096:
        run_cmd(["ffmpeg", "-y", "-i", str(src_wav), "-t", str(max_sec), "-ac", "1", "-ar", "44100", "-b:a", "192k", str(dst_mp3)], check=True)


def main():
    parser = argparse.ArgumentParser(description="auto-video-remake 纯净人声剥离（≤15秒）")
    parser.add_argument("video_path", help="原视频路径")
    parser.add_argument("output_mp3", help="输出纯净人声 MP3 路径")
    parser.add_argument("--max-sec", type=int, default=15, help="最长截取秒数（默认15秒）")
    args = parser.parse_args()

    video_path = Path(args.video_path).resolve()
    output_mp3 = Path(args.output_mp3).resolve()
    if not video_path.exists():
        raise FileNotFoundError(f"原视频不存在: {video_path}")

    with tempfile.TemporaryDirectory(prefix="wp_vocal_") as tmp:
        tmp_dir = Path(tmp)
        raw_wav = tmp_dir / "raw.wav"
        run_cmd(["ffmpeg", "-y", "-i", str(video_path), "-t", "45", "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(raw_wav)], check=True)

        vocal_wav, mode = raw_wav, "ffmpeg_fallback"
        if ensure_audio_separator():
            try:
                vocal_wav = separate_vocals(raw_wav, tmp_dir)
                mode = f"audio_separator:{PREFERRED_MODEL}"
            except Exception as e:
                print(f"[WARN] 人声分离异常，回退 ffmpeg 抽轨: {e}", flush=True)

        trim_clean_speech(vocal_wav, output_mp3, max_sec=min(max(args.max_sec, 3), 15))
        print(f"VOCAL_READY | {mode} | {output_mp3}", flush=True)


if __name__ == "__main__":
    main()
