"""Independent yt-dlp download module for the Android application.

Owns extraction, download options, retry handling, metadata normalization,
and local-file discovery. Queue state and service controls are injected.
"""
import hashlib
import time
from pathlib import Path

try:
    import yt_dlp
except Exception:
    yt_dlp = None

VIDEO_EXTENSIONS = (".mp4", ".m4v", ".mov", ".webm", ".mkv")
TRANSIENT_ERROR_MARKERS = (
    "ssl", "unexpected eof", "eof occurred", "remote end closed",
    "connection reset", "connection aborted", "timed out",
    "temporarily unavailable", "network is unreachable",
)

def is_available():
    return yt_dlp is not None

def get_version():
    if yt_dlp is None:
        return "unavailable"
    return getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")

def _is_video(path):
    return path.suffix.lower() in VIDEO_EXTENSIONS

def _flatten_entries(info):
    entries = info.get("entries") or [info]
    flattened = []
    for entry in entries:
        if not entry:
            continue
        nested = entry.get("entries")
        if nested:
            flattened.extend(item for item in nested if item)
        else:
            flattened.append(entry)
    return flattened

def _collect_downloads(info, folder):
    found = []
    seen_paths = set()
    for entry in _flatten_entries(info):
        candidates = []
        for item in entry.get("requested_downloads") or []:
            if item.get("filepath"):
                candidates.append(Path(item["filepath"]))
        if entry.get("filepath"):
            candidates.append(Path(entry["filepath"]))
        media_id = str(entry.get("id") or "")
        if media_id:
            candidates.extend(folder.glob("*" + media_id + ".*"))
        path = next((p for p in candidates if p.is_file() and not p.name.endswith((".part", ".ytdl"))), None)
        if path is None or path in seen_paths:
            continue
        seen_paths.add(path)
        found.append({"path": path, "is_video": _is_video(path),
                      "id": media_id or hashlib.sha1(str(path).encode()).hexdigest()[:12]})
    if not found:
        for path in sorted(folder.iterdir()):
            if path.is_file() and not path.name.endswith((".part", ".ytdl")) and path not in seen_paths:
                found.append({"path": path, "is_video": _is_video(path),
                              "id": hashlib.sha1(path.name.encode()).hexdigest()[:12]})
    return found

def extract_files(url, folder, stop_check=None, log_warning=None):
    """Download a URL and return media metadata plus its description."""
    if yt_dlp is None:
        raise RuntimeError("yt-dlp failed to import. Check embedded Python packages.")
    stop_check = stop_check or (lambda: False)
    log_warning = log_warning or (lambda *args, **kwargs: None)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    def progress_hook(_status):
        if stop_check():
            raise yt_dlp.utils.DownloadError("Download stopped by user")

    options = {
        "outtmpl": str(folder / "%(autonumber)03d-%(id)s.%(ext)s"),
        "format": "best[height=360]/best[height=480]/best[height=720]/best[height<=360]/best[height<=480]/best[height<=720]/best",
        "noplaylist": False, "ignoreerrors": False, "quiet": True, "no_warnings": True,
        "retries": 10, "fragment_retries": 10, "extractor_retries": 5, "socket_timeout": 45,
        "merge_output_format": "mp4", "progress_hooks": [progress_hook],
    }
    info = None
    for attempt in range(1, 4):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            break
        except Exception as exc:
            message = str(exc).lower()
            transient = any(marker in message for marker in TRANSIENT_ERROR_MARKERS)
            if not transient or attempt >= 3 or stop_check():
                raise
            delay = attempt * 4
            log_warning("Temporary Instagram connection error (%s), retrying extraction in %d seconds (attempt %d/3).",
                        type(exc).__name__, delay, attempt)
            for _ in range(delay * 4):
                if stop_check():
                    raise InterruptedError("Download stopped by user")
                time.sleep(0.25)
    if not info:
        raise RuntimeError("yt-dlp returned no information for this Instagram URL.")
    found = _collect_downloads(info, folder)
    if not found:
        raise RuntimeError("yt-dlp finished but no downloaded media files were found.")
    return found, (info.get("description") or "")
