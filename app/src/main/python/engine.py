"""On-device Instagram downloader engine.

The Android service calls start(files_dir, settings_json). All progress is written
to downloader.log so the UI can display diagnostics without requiring ADB.
"""
import asyncio
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from telethon import TelegramClient
from telegram_https import DC_HOSTS, TelegramHttpsConnection

from downloader import extract_files, is_available as downloader_available, get_version as downloader_version

ROOT = None
LOG = logging.getLogger("instagram_bulk_android")
PAUSED = threading.Event()
PAUSED.set()
STOP = threading.Event()
ACTIVE = False
CONFIG = {}


class ConsecutiveDuplicateFilter(logging.Filter):
    """Suppress only immediately repeated identical records."""
    def __init__(self):
        super().__init__()
        self.previous = None

    def filter(self, record):
        key = (record.levelno, record.getMessage())
        if key == self.previous:
            return False
        self.previous = key
        return True


def setup_logging(root):
    global LOG
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "downloader.log"
    logger = logging.getLogger("instagram_bulk_android")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    file_handler = RotatingFileHandler(str(log_path), maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.addFilter(ConsecutiveDuplicateFilter())
    logger.addHandler(file_handler)
    LOG = logger


def log_exception(message):
    LOG.exception(message)


def db_open():
    db = sqlite3.connect(str(ROOT / "progress.sqlite3"), timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE IF NOT EXISTS posts(
        url TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS chunks(
        url TEXT NOT NULL, chunk_no INTEGER NOT NULL, signature TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(url,chunk_no))""")
    db.commit()
    return db


MTProto_BOT_UPLOAD_LIMIT = 2_000_000_000


def send_telethon(items, caption, chat_id, force_document=False):
    """Send one file or an album exclusively through Telethon MTProto over HTTPS."""
    if isinstance(items, dict):
        items = [items]
    if not items:
        raise ValueError("No files were supplied for Telegram upload.")
    if len(items) > 10:
        raise ValueError("Telegram media albums can contain at most 10 files.")

    total_bytes = 0
    for item in items:
        path = item["path"]
        if not path.is_file():
            raise FileNotFoundError("Upload file does not exist: %s" % path.name)
        size = path.stat().st_size
        if size > MTProto_BOT_UPLOAD_LIMIT:
            raise RuntimeError(
                "%s is larger than the supported 2 GB MTProto bot upload limit."
                % path.name
            )
        total_bytes += size

    api_id = str(CONFIG.get("API_ID", "")).strip()
    api_hash = str(CONFIG.get("API_HASH", "")).strip()
    if not api_id or not api_hash:
        raise RuntimeError("API_ID and API_HASH are required for Telegram uploads.")

    session_dir = ROOT / "telethon"
    session_dir.mkdir(parents=True, exist_ok=True)
    last_progress = [-5]

    async def upload():
        client = TelegramClient(
            str(session_dir / "instagram_bulk_bot"),
            int(api_id),
            api_hash,
            connection=TelegramHttpsConnection,
            request_retries=5,
            connection_retries=5,
            retry_delay=2,
            auto_reconnect=True,
            flood_sleep_threshold=60,
        )
        dc_id = client.session.dc_id if client.session.dc_id in DC_HOSTS else 2
        client.session.set_dc(dc_id, DC_HOSTS[dc_id], 443)
        client.session.save()
        try:
            await client.start(bot_token=CONFIG["BOT_TOKEN"])

            def progress(current, total):
                if not total:
                    return
                percent = int(current * 100 / total)
                if percent >= last_progress[0] + 5 or current >= total:
                    last_progress[0] = percent
                    LOG.info(
                        "Telethon HTTPS upload: %d%% (%.1f/%.1f MB).",
                        percent,
                        current / 1048576.0,
                        total / 1048576.0,
                    )

            paths = [str(item["path"]) for item in items]
            is_album = len(items) > 1
            await client.send_file(
                chat_id,
                paths if is_album else paths[0],
                caption=(
                    [((caption or "")[:1024])] + [""] * (len(items) - 1)
                    if is_album else ((caption or "")[:1024] or None)
                ),
                force_document=bool(force_document),
                supports_streaming=bool(
                    not force_document and any(item["is_video"] for item in items)
                ),
                progress_callback=progress,
            )
        finally:
            await client.disconnect()

    label = "album (%d files)" % len(items) if len(items) > 1 else items[0]["path"].name
    LOG.info(
        "Sending %s through Telethon MTProto over HTTPS on port 443 (%.1f MB total).",
        label,
        total_bytes / 1048576.0,
    )
    try:
        asyncio.run(upload())
    except Exception as exc:
        raise RuntimeError(
            "Telethon HTTPS MTProto upload failed (%s): %s"
            % (type(exc).__name__, exc)
        ) from exc


def send_single(item, caption, chat_id, force_document=False):
    """Send a single media file or document through Telethon only."""
    return send_telethon(
        item,
        caption,
        chat_id,
        force_document=force_document,
    )


def send_album(files, caption, chat_id):
    """Send a media group through one Telethon MTProto request."""
    if len(files) == 1:
        return send_single(files[0], caption, chat_id)
    return send_telethon(files, caption, chat_id)

def wait_if_paused():
    while not PAUSED.is_set():
        if STOP.is_set():
            raise InterruptedError("Stop requested")
        time.sleep(0.4)
    if STOP.is_set():
        raise InterruptedError("Stop requested")


def send_database_backup(db, index, total, url):
    backup_chat = CONFIG.get("BACKUP_CHAT_ID") or CONFIG.get("OWNER_ID")
    if not backup_chat:
        return
    backup = ROOT / "progress-backup.sqlite3"
    try:
        db.commit()
        target = sqlite3.connect(str(backup))
        try:
            db.backup(target)
        finally:
            target.close()
        backup_item = {"path": backup, "is_video": False}
        send_single(
            backup_item,
            "Database checkpoint after link %d/%d\n%s" % (index, total, url),
            backup_chat,
            force_document=True,
        )
        LOG.info("Database backup sent to Telegram chat %s.", backup_chat)
    except Exception:
        LOG.exception("Database backup failed")
    finally:
        try:
            backup.unlink(missing_ok=True)
        except Exception:
            pass


def run_queue():
    global ACTIVE
    ACTIVE = True
    db = db_open()
    try:
        links_path = ROOT / "links.txt"
        if not links_path.exists():
            raise FileNotFoundError("links.txt was not found in app storage.")
        links = []
        seen = set()
        for line in links_path.read_text(encoding="utf-8-sig").splitlines():
            url = line.strip()
            if url and not url.startswith("#") and url not in seen:
                links.append(url)
                seen.add(url)
        LOG.info("Queue started: %d unique Instagram links.", len(links))
        for index, url in enumerate(links, 1):
            if STOP.is_set():
                LOG.warning("Stop requested. Queue stopped before next link.")
                break
            row = db.execute("SELECT status FROM posts WHERE url=?", (url,)).fetchone()
            if row and row[0] == "done":
                LOG.info("[%d/%d] Already completed; skipping %s", index, len(links), url)
                continue
            key = hashlib.sha1(url.encode()).hexdigest()[:16]
            folder = ROOT / "downloads" / key
            try:
                wait_if_paused()
                LOG.info("[%d/%d] Extracting and downloading: %s", index, len(links), url)
                db.execute("""INSERT INTO posts(url,status,attempts) VALUES(?,'processing',1)
                    ON CONFLICT(url) DO UPDATE SET status='processing',attempts=attempts+1,last_error=NULL,
                    updated_at=CURRENT_TIMESTAMP""", (url,))
                db.commit()
                media, description = extract_files(url, folder, stop_check=STOP.is_set, log_warning=LOG.warning)
                caption = (url + ("\n\n" + description if description else ""))[:1024]
                LOG.info("[%d/%d] Downloaded %d media item(s).", index, len(links), len(media))
                chunks = [media[i:i+10] for i in range(0, len(media), 10)]
                for chunk_no, chunk in enumerate(chunks):
                    wait_if_paused()
                    sig = hashlib.sha256("|".join(x["id"] for x in chunk).encode()).hexdigest()
                    sent = db.execute("SELECT signature,status FROM chunks WHERE url=? AND chunk_no=?",
                                      (url, chunk_no)).fetchone()
                    if sent and sent[0] == sig and sent[1] == "sent":
                        LOG.info("Album %d already sent; skipping.", chunk_no + 1)
                        continue
                    upload_bytes = sum(item["path"].stat().st_size for item in chunk)
                    LOG.info("[%d/%d] Uploading batch %d/%d: %d file(s), %.1f MB.",
                             index, len(links), chunk_no + 1, len(chunks), len(chunk),
                             upload_bytes / (1024.0 * 1024.0))
                    if len(chunk) == 1:
                        send_single(chunk[0], caption if chunk_no == 0 else "", CONFIG["TARGET_CHAT_ID"])
                    else:
                        send_album(chunk, caption if chunk_no == 0 else "", CONFIG["TARGET_CHAT_ID"])
                    db.execute("""INSERT INTO chunks(url,chunk_no,signature,status) VALUES(?,?,?,'sent')
                        ON CONFLICT(url,chunk_no) DO UPDATE SET signature=excluded.signature,status='sent',
                        updated_at=CURRENT_TIMESTAMP""", (url, chunk_no, sig))
                    db.commit()
                    LOG.info("[%d/%d] Album %d/%d sent successfully.", index, len(links), chunk_no + 1, len(chunks))
                    delay_end = time.monotonic() + max(0.0, float(CONFIG.get("REQUEST_DELAY", "2")))
                    while time.monotonic() < delay_end:
                        wait_if_paused()
                        time.sleep(min(0.25, delay_end - time.monotonic()))
                db.execute("UPDATE posts SET status='done',last_error=NULL,updated_at=CURRENT_TIMESTAMP WHERE url=?", (url,))
                db.commit()
                LOG.info("[%d/%d] Completed successfully.", index, len(links))
            except InterruptedError:
                db.execute("UPDATE posts SET status='pending',updated_at=CURRENT_TIMESTAMP WHERE url=?", (url,))
                db.commit()
                LOG.warning("Queue interrupted by user.")
                break
            except Exception as exc:
                if STOP.is_set():
                    db.execute("UPDATE posts SET status='pending',last_error=NULL,updated_at=CURRENT_TIMESTAMP WHERE url=?", (url,))
                    db.commit()
                    LOG.info("Stop acknowledged. Current item returned to pending.")
                    break
                db.execute("UPDATE posts SET status='failed',last_error=?,updated_at=CURRENT_TIMESTAMP WHERE url=?",
                           (str(exc)[:1000], url))
                db.commit()
                LOG.exception("[%d/%d] Download or upload failed: %s", index, len(links), url)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
                send_database_backup(db, index, len(links), url)
        counts = {s: db.execute("SELECT COUNT(*) FROM posts WHERE status=?", (s,)).fetchone()[0]
                  for s in ("done", "failed", "pending", "processing")}
        LOG.info("Queue ended. " + ", ".join("%s=%s" % x for x in counts.items()))
    finally:
        db.close()
        ACTIVE = False


def start(files_dir, settings_json):
    global ROOT, CONFIG
    ROOT = Path(files_dir)
    setup_logging(ROOT)
    try:
        CONFIG = json.loads(settings_json)
        required = ("BOT_TOKEN", "API_ID", "API_HASH", "TARGET_CHAT_ID")
        missing = [x for x in required if not str(CONFIG.get(x, "")).strip()]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing))
        if not downloader_available():
            raise RuntimeError("yt-dlp failed to import. Check embedded Python packages.")
        LOG.info("Downloader engine initialized. yt-dlp version: %s", downloader_version())
        LOG.info("Destination chat: %s", CONFIG["TARGET_CHAT_ID"])
        if ACTIVE:
            LOG.warning("A queue is already active.")
            return "Queue already running"
        if CONFIG.get("STOP_REQUESTED"):
            STOP.set()
        else:
            STOP.clear()
        if CONFIG.get("PAUSE_REQUESTED") and not STOP.is_set():
            PAUSED.clear()
        else:
            PAUSED.set()
        run_queue()
        return "Queue finished"
    except Exception:
        LOG.exception("Engine startup/runtime error")
        raise


def pause():
    PAUSED.clear()
    LOG.info("Pause requested; downloader will pause at the next safe checkpoint.")


def resume():
    was_paused = not PAUSED.is_set()
    PAUSED.set()
    if was_paused:
        LOG.info("Downloader resumed.")


def stop():
    already_stopping = STOP.is_set()
    STOP.set()
    PAUSED.set()
    if not already_stopping:
        LOG.info("Stop requested; cancelling extraction and stopping at the next safe checkpoint.")
