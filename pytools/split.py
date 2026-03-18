
#!/usr/bin/env python3
import argparse
import subprocess
from pathlib import Path

def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip())
    return p.stdout

def get_duration(video_path: Path) -> float:
    out = run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path)
    ])
    return float(out.strip())

def get_keyframes(video_path: Path):
    """
    Returns sorted list of keyframe timestamps (seconds) for the first video stream.
    """
    out = run([
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-skip_frame", "nokey",
        "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time",
        "-of", "csv=p=0",
        str(video_path)
    ])
    kfs = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            kfs.append(float(line))
        except ValueError:
            pass
    kfs = sorted(set(kfs))
    # Ensure 0 is present (some files report first keyframe slightly > 0)
    if not kfs or kfs[0] > 0.001:
        kfs = [0.0] + kfs
    return kfs

def find_cut(kfs, start, max_len):
    """
    Find the last keyframe <= start + max_len.
    Returns cut_time or None if no suitable keyframe exists.
    """
    limit = start + max_len + 1e-6
    # keyframes list is sorted; scan from end-ish
    # simple reverse scan is fine for typical sizes
    for t in reversed(kfs):
        if t <= limit and t > start + 1e-6:
            return t
    return None

def split_lossless_under(video_path: Path, out_dir: Path, max_len: float = 20.0)->list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = get_duration(video_path)
    kfs = get_keyframes(video_path)

    stem = video_path.stem
    start = 0.0
    idx = 0

    while start < duration - 0.01:
        cut = find_cut(kfs, start, max_len)

        if cut is None:
            # No keyframe within (start, start+max_len] → cannot guarantee <=max_len losslessly
            # Give a clear, actionable error.
            next_kf = next((t for t in kfs if t > start + 1e-6), None)
            raise RuntimeError(
                f"Cannot split losslessly into <= {max_len}s chunks.\n"
                f"No keyframe found within {max_len}s after t={start:.3f}s.\n"
                f"Next keyframe is at t={next_kf:.3f}s (gap {(next_kf-start):.3f}s).\n"
                f"Options: re-encode (exact timing), accept >{max_len}s, or allow non-keyframe splits (may glitch)."
            )

        out_path = out_dir / f"{stem}_seg_{idx:03d}.mp4"

        # Lossless segment extraction:
        # -ss before -i is fast seeking but can be inaccurate for non-keyframe start; we ALWAYS start at a keyframe,
        # so it's safe and fast.
        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            "-ss", f"{start:.6f}",
            "-to", f"{cut:.6f}",
            "-i", str(video_path),
            "-map", "0",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-reset_timestamps", "1",
            str(out_path)
        ]
        print(" ".join(cmd))
        subprocess.run(cmd, check=True)

        start = cut
        idx += 1


