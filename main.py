
from __future__ import annotations

import os
import json
import time
import uuid
import shutil
import subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List

import requests
from dotenv import load_dotenv

from azure.storage.blob import (
    BlobServiceClient,
    ContentSettings,
    generate_blob_sas,
    BlobSasPermissions,
)

# Your splitter:
from pytools.split import split_lossless_under


# ---------------------------
# Config + helpers
# ---------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_conn_str(conn_str: str) -> tuple[Optional[str], Optional[str]]:
    parts = dict(item.split("=", 1) for item in conn_str.split(";") if "=" in item)
    return parts.get("AccountName"), parts.get("AccountKey")


def guess_content_type(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".mp4":
        return "video/mp4"
    if suf in (".mov", ".qt"):
        return "video/quicktime"
    return "application/octet-stream"


def log_jsonl(record: dict, log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def has_ffprobe() -> bool:
    return shutil.which("ffprobe") is not None


def ffprobe_duration_seconds(video_path: Path) -> Optional[float]:
    """
    Optional: returns duration using ffprobe if available, else None.
    """
    if not has_ffprobe():
        return None
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nokey=1:noprint_wrappers=1",
            str(video_path)
        ]
        out = subprocess.check_output(cmd, text=True).strip()
        return float(out)
    except Exception:
        return None


def list_videos(video_dir: Path) -> List[Path]:
    exts = {".mp4", ".mov"}
    return sorted([p for p in video_dir.iterdir() if p.is_file() and p.suffix.lower() in exts])


# ---------------------------
# Azure: upload + SAS
# ---------------------------

def ensure_container(bsc: BlobServiceClient, container: str):
    cc = bsc.get_container_client(container)
    try:
        cc.create_container()
    except Exception:
        pass
    return cc


def upload_to_blob(container_client, local_path: Path, blob_prefix: str = "incoming/") -> Dict[str, str]:
    uid = uuid.uuid4().hex[:10]
    blob_name = f"{blob_prefix}{local_path.stem}__{uid}{local_path.suffix}".lstrip("/")
    blob_client = container_client.get_blob_client(blob_name)

    content_settings = ContentSettings(content_type=guess_content_type(local_path))
    with local_path.open("rb") as f:
        blob_client.upload_blob(f, overwrite=True, content_settings=content_settings)

    return {
        "container": container_client.container_name,
        "blob_name": blob_name,
        "blob_url": blob_client.url,
    }


def make_read_sas_url(
    account_name: str,
    account_key: str,
    container: str,
    blob_name: str,
    blob_url_base: str,
    hours: int = 24,
) -> str:
    """
    Create read-only SAS URL valid for `hours`.
    SAS = permissions + expiry. [1](https://learn.microsoft.com/en-us/azure/storage/blobs/sas-service-create-python)[2](https://learn.microsoft.com/en-us/python/api/azure-storage-blob/azure.storage.blob?view=azure-python)
    """
    start = utcnow() - timedelta(minutes=5)      # clock skew buffer
    expiry = utcnow() + timedelta(hours=hours)

    sas = generate_blob_sas(
        account_name=account_name,
        account_key=account_key,
        container_name=container,
        blob_name=blob_name,
        permission=BlobSasPermissions(read=True),
        start=start,
        expiry=expiry,
    )
    return f"{blob_url_base}?{sas}"


# ---------------------------
# Kling: submit + poll + extract MP3 URL
# ---------------------------

def kling_post_video_to_audio(
    base_url: str,
    api_token: str,
    video_url: str,
    sound_effect_prompt: str = "",
    bgm_prompt: str = "",
    asmr_mode: bool = False,
    external_task_id: str = "",
    callback_url: str = "",
    timeout_s: int = 60,
) -> Dict[str, Any]:
    """
    POST /v1/audio/video-to-audio with video_url and Bearer auth. [3](https://app.klingai.com/global/dev/document-api/quickStart/userManual)[4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    """
    endpoint = f"{base_url.rstrip('/')}/v1/audio/video-to-audio"
    headers = {
        "Authorization": f"Bearer {api_token}",  # Bearer token format [3](https://app.klingai.com/global/dev/document-api/quickStart/userManual)[4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {"video_url": video_url}  # either video_url OR video_id [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    if sound_effect_prompt:
        payload["sound_effect_prompt"] = sound_effect_prompt[:200]
    if bgm_prompt:
        payload["bgm_prompt"] = bgm_prompt[:200]
    if asmr_mode:
        payload["asmr_mode"] = True
    if external_task_id:
        payload["external_task_id"] = external_task_id
    if callback_url:
        payload["callback_url"] = callback_url

    r = requests.post(endpoint, headers=headers, json=payload, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def kling_get_task(base_url: str, api_token: str, task_id: str, timeout_s: int = 60) -> Dict[str, Any]:
    """
    GET /v1/audio/video-to-audio/{task_id}. [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    """
    endpoint = f"{base_url.rstrip('/')}/v1/audio/video-to-audio/{task_id}"
    headers = {"Authorization": f"Bearer {api_token}"}  # Bearer token [3](https://app.klingai.com/global/dev/document-api/quickStart/userManual)[4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    r = requests.get(endpoint, headers=headers, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def wait_for_kling(
    base_url: str,
    api_token: str,
    task_id: str,
    poll_interval_s: int = 10,
    timeout_s: int = 30 * 60,
) -> Dict[str, Any]:
    """
    Poll until task_status in {succeed, failed}. [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    """
    t0 = time.time()
    while True:
        resp = kling_get_task(base_url, api_token, task_id)
        status = (resp.get("data") or {}).get("task_status")
        if status in ("succeed", "failed"):
            return resp
        if time.time() - t0 > timeout_s:
            raise TimeoutError(f"Timed out waiting for task {task_id}, last status={status}")
        time.sleep(poll_interval_s)


def extract_mp3_url(task_resp: Dict[str, Any]) -> Optional[str]:
    """
    On succeed, MP3 URL appears in task_result.audios[].url_mp3. [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
    """
    data = task_resp.get("data") or {}
    task_result = data.get("task_result") or {}
    audios = task_result.get("audios") or []
    if not audios:
        return None
    return audios[0].get("url_mp3")


def download_file(url: str, out_path: Path, timeout_s: int = 180) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=timeout_s) as r:
        r.raise_for_status()
        with out_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)


# ---------------------------
# Main pipeline
# ---------------------------

def main():
    base = Path(__file__).resolve().parent

    # Load .env from same directory as this script
    load_dotenv(dotenv_path=base / ".env")

    # Folders as you described
    video_dir = base / "video"
    processed_dir = base / "processed"
    parts_dir = processed_dir / "video_parts"
    mp3_dir = processed_dir / "mp3"
    log_path = processed_dir / "kling_log.jsonl"

    video_dir.mkdir(parents=True, exist_ok=True)
    parts_dir.mkdir(parents=True, exist_ok=True)
    mp3_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)

    # Env config
    conn_str = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
    container = os.getenv("AZURE_CONTAINER", "kling-input")

    kling_token = os.getenv("KLING_API_TOKEN", "")
    kling_base_url = os.getenv("KLING_BASE_URL", "https://api-beijing.klingai.com")

    # Optional prompts
    sfx_prompt = os.getenv("KLING_SFX_PROMPT", "")
    bgm_prompt = os.getenv("KLING_BGM_PROMPT", "")
    asmr_mode = os.getenv("KLING_ASMR_MODE", "false").lower() == "true"

    # Behavior knobs
    sas_hours = int(os.getenv("SAS_HOURS", "24"))
    poll_interval = int(os.getenv("POLL_INTERVAL_SECONDS", "10"))
    poll_timeout = int(os.getenv("POLL_TIMEOUT_SECONDS", str(30 * 60)))
    blob_prefix = os.getenv("BLOB_PREFIX", "incoming/")

    # Guards
    if not conn_str:
        raise RuntimeError("Missing AZURE_STORAGE_CONNECTION_STRING in .env")
    if not kling_token:
        raise RuntimeError("Missing KLING_API_TOKEN in .env")

    account_name, account_key = parse_conn_str(conn_str)
    if not account_name or not account_key:
        raise RuntimeError("Connection string must include AccountName and AccountKey (needed to generate SAS).")

    bsc = BlobServiceClient.from_connection_string(conn_str)
    container_client = ensure_container(bsc, container)

    videos = list_videos(video_dir)
    if not videos:
        print(f"No .mp4/.mov found in {video_dir}")
        return

    print(f"Found {len(videos)} input video(s) in {video_dir}")
    if not has_ffprobe():
        print("Note: ffprobe not found. Script will not enforce 3–20s checks beyond your splitting.")

    for video_path in videos:
        print(f"\n=== Processing: {video_path.name} ===")

        # 1) Split losslessly into <=20s parts
        out_dir = parts_dir / video_path.stem
        out_dir.mkdir(parents=True, exist_ok=True)

        try:
            parts = split_lossless_under(video_path=video_path, out_dir=out_dir, max_len=20.0)
        except Exception as e:
            log_jsonl({"source_video": str(video_path), "error": f"split failed: {e}"}, log_path)
            continue

        if not parts:
            log_jsonl({"source_video": str(video_path), "warning": "split returned no parts"}, log_path)
            continue

        for idx, part_path in enumerate(parts, start=1):
            # Optional duration gate: Kling requires 3.0–20.0s for uploaded video_url tasks. [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
            dur = ffprobe_duration_seconds(part_path)
            if dur is not None and dur < 3.0:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "duration_s": dur,
                    "skipped": True,
                    "reason": "duration < 3.0s (Kling constraint)"
                }, log_path)
                continue

            # Size gate: Kling accepts <=100MB per clip. [4](https://app.klingai.com/cn/dev/document-api/apiReference/model/videoToAudio)
            size_mb = part_path.stat().st_size / (1024 * 1024)
            if size_mb > 100:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "size_mb": round(size_mb, 2),
                    "skipped": True,
                    "reason": "part > 100MB (Kling constraint)"
                }, log_path)
                continue

            # 2) Upload to Azure
            try:
                azure_info = upload_to_blob(container_client, part_path, blob_prefix=blob_prefix)
                sas_url = make_read_sas_url(
                    account_name=account_name,
                    account_key=account_key,
                    container=azure_info["container"],
                    blob_name=azure_info["blob_name"],
                    blob_url_base=azure_info["blob_url"],
                    hours=sas_hours,
                )
            except Exception as e:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "error": f"azure upload/sas failed: {e}"
                }, log_path)
                continue

            # 3) Submit to Kling
            external_task_id = f"{video_path.stem}_p{idx:03d}_{uuid.uuid4().hex[:8]}"
            try:
                create_resp = kling_post_video_to_audio(
                    base_url=kling_base_url,
                    api_token=kling_token,
                    video_url=sas_url,
                    sound_effect_prompt=sfx_prompt,
                    bgm_prompt=bgm_prompt,
                    asmr_mode=asmr_mode,
                    external_task_id=external_task_id,
                )
            except Exception as e:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "sas_url": sas_url,
                    "error": f"kling POST failed: {e}"
                }, log_path)
                continue

            task_id = (create_resp.get("data") or {}).get("task_id")
            log_jsonl({
                "source_video": str(video_path),
                "part_video": str(part_path),
                "part_index": idx,
                "duration_s": dur,
                "size_mb": round(size_mb, 3),
                "azure": azure_info,
                "sas_url_24h": sas_url,
                "kling_create": create_resp,
                "task_id": task_id,
            }, log_path)

            if not task_id:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "error": "No task_id returned from Kling",
                    "kling_create": create_resp
                }, log_path)
                continue

            # 4) Poll for result
            try:
                status_resp = wait_for_kling(
                    base_url=kling_base_url,
                    api_token=kling_token,
                    task_id=task_id,
                    poll_interval_s=poll_interval,
                    timeout_s=poll_timeout,
                )
            except Exception as e:
                log_jsonl({
                    "source_video": str(video_path),
                    "part_video": str(part_path),
                    "part_index": idx,
                    "task_id": task_id,
                    "error": f"kling poll failed: {e}",
                }, log_path)
                continue

            status = (status_resp.get("data") or {}).get("task_status")
            log_jsonl({
                "source_video": str(video_path),
                "part_video": str(part_path),
                "part_index": idx,
                "task_id": task_id,
                "task_status": status,
                "kling_status": status_resp,
            }, log_path)

            # 5) Download MP3 on success
            if status == "succeed":
                mp3_url = extract_mp3_url(status_resp)
                if mp3_url:
                    mp3_name = f"{video_path.stem}__p{idx:03d}__{task_id}.mp3"
                    mp3_path = mp3_dir / mp3_name
                    try:
                        download_file(mp3_url, mp3_path)
                        log_jsonl({
                            "source_video": str(video_path),
                            "part_video": str(part_path),
                            "part_index": idx,
                            "task_id": task_id,
                            "downloaded_mp3": str(mp3_path),
                            "mp3_url": mp3_url,
                        }, log_path)
                        print(f"Downloaded MP3 -> {mp3_path}")
                    except Exception as e:
                        log_jsonl({
                            "source_video": str(video_path),
                            "part_video": str(part_path),
                            "part_index": idx,
                            "task_id": task_id,
                            "mp3_url": mp3_url,
                            "error": f"mp3 download failed: {e}"
                        }, log_path)
                else:
                    log_jsonl({
                        "source_video": str(video_path),
                        "part_video": str(part_path),
                        "part_index": idx,
                        "task_id": task_id,
                        "task_status": status,
                        "warning": "No url_mp3 found in succeed response"
                    }, log_path)

        print(f"Finished: {video_path.name}")

    print("\nAll done.")
    print(f"MP3 output folder: {mp3_dir}")
    print(f"Log file: {log_path}")
