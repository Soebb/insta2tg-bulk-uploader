# Android app (on-device mode)

This branch starts a standalone Android application. The app is intended to run yt-dlp on the phone through Chaquopy; it does not depend on a cloud worker.

## Current foundation

- Settings screen for Telegram credentials and destination chat.
- Import of a local `links.txt` using Android's document picker.
- Foreground service scaffold for long-running work.
- Embedded Python runtime with yt-dlp and a persistent app-private working directory.
- GitHub Actions workflow which builds and uploads a debug APK artifact.

The Android engine now includes the download queue, SQLite checkpoints, database backup, pause/resume/stop controls, and temporary-media cleanup. Every Telegram upload path in the Android engine uses Telethon MTProto over HTTPS/TLS on port 443: individual photos/videos, albums, and database backups. The Android engine does not call `api.telegram.org` or use the Telegram Bot HTTP API. This transport change should still be exercised on-device with small photos, videos, mixed carousels, and backup delivery before a large production queue.

## Configuration

Required: `BOT_TOKEN`, `API_ID`, `API_HASH`, `TARGET_CHAT_ID`. All four are required because every Telegram operation now uses Telethon MTProto.

Optional: `OWNER_ID`, `BACKUP_CHAT_ID`.

Values are stored in app-private preferences on the device. Do not share the APK with credentials saved in it.

## Build

Push to `android-native-downloader` or run the **Android Debug APK** workflow manually. Download the `instagram-bulk-downloader-debug` artifact from the Actions run.

## Compatibility

Chaquopy requires Android API 24 or later. The app currently targets Android 12+ behavior and includes ARM ABIs for common phones. Network, battery and foreground-service restrictions vary by Android version and device vendor.
