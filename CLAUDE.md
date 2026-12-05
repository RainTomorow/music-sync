# CLAUDE.md - Music Sync Project Guide

## Overview

This project is a hybrid home-cloud music synchronization and tagging ecosystem designed to bridge a resource-constrained home server (Raspberry Pi 1) and mobile devices (Android).

The ecosystem consists of two core components:
1. **Server & Web App (`/home/pi/webapp` on Raspberry Pi)**: A lightweight Python Flask dashboard and tagging engine providing library exploration, album art previews/uploads, manual tag editing, folder grouping, metadata filters, track deletion, and background metadata enrichment.
2. **Android Sync Client (`android-app/`)**: A native Android app (Kotlin + Jetpack Compose) running an SFTP background service that provides two-way synchronization (`Push`, `Pull`, `Merge`), atomic transfers, conflict resolution with rich comparisons, and dynamic playlist translation.

---

## 🍓 Raspberry Pi Architecture & Deployment

### Hardware & Environment
- **Device**: Raspberry Pi 1 (700MHz single-core ARM, ~512MB RAM).
- **IP Address**: `<pi-ip>`
- **SSH User**: `pi` | **Port**: `22`
- **Music Storage Directory**: `/home/pi/Music`
- **Web App Directory**: `/home/pi/webapp`
- **Web GUI Port**: `4700` (`http://<pi-ip>:4700`)

### Server Files & Web Features (`/home/pi/webapp`)
- `app.py`: Flask web dashboard server. Must run with `debug=False, threaded=True`. `MUSIC_DIR` env var overrides the music path (used by tests).
  - **Lazy Scanning & Pagination**: Scans file paths without opening audio files (sorted by folder, then name), paginates *first* and only runs Mutagen on the 100 items visible on the current page.
  - **Metadata cache (`META_CACHE`)**: track status + title/artist/album keyed by relative path and `mtime`, persisted to `~/.cache/musicsync/meta_cache_v2.json` (when the status logic changes, bump the file name or drop just the affected entries on load, as `_load_meta_cache` does for `instrumental`).
  - **Filters**: `art`/`synced`/`plain`/`inst` (`yes`/`no`), full-text `q`, folder `dir`. Library stats chips are computed from the cache only (never open files).
  - **Row rendering**: per-row presentation (quoted path, badge HTML, subtitle) is precomputed in Python; per-row Jinja filters are the main page-render cost on a Pi 1.
  - **API**: `/api/tags` (GET/POST; title/artist/album/lyrics always written, albumartist/date/tracknumber/discnumber/genre only when sent), `/api/track` (fresh status of one file), `/api/cover` (`?thumb=1` = disk-cached 64px JPEG), `/api/audio` (Range streaming for the editor player), `/api/lyrics/search`, `/api/delete` (permanent unlink).
  - **Tagger jobs**: `/api/tag` (+ legacy `/tag`), `/api/tag/status?since=N` (incremental log), `/api/tag/jobs?v=VERSION` (`{"unchanged": true}` when nothing changed), `/api/tag/cancel`, `/api/tag/clear`.
- `manual_tagger.py`: Mutagen layer for FLAC, MP3 and M4A: tag read/write, cover get/set/validation/thumbnails, and `inspect_audio()` (status + list tags from one open). Lyrics that only say `[Instrumental]` (`INSTRUMENTAL_LYRICS`) mark a track with no vocals: status `instrumental`, not plain lyrics. Shared by the dashboard and `bot.py`; keep it free of heavy imports.
- `lyrics.py`: LRCLIB → NetEase → Genius lookup. Candidates are scored on title/artist/duration/album with Unicode folding and Cyrillic↔Latin transliteration; synced lyrics must fit the recording length; translations, karaoke/live/remix versions and wrong-script lyrics are rejected. All network I/O goes through `lyrics._get` (tests replace it). Uses `requests` + stdlib only.
- `bot.py`: tagging pipeline (beets passes, MusicBrainz original release, cover art, `lyrics.find_lyrics`). Shares one keep-alive `requests` session (`lyrics.session`). Skips `beet write` unless the import logged a write error (import already writes tags). Track identity: when the filename's artist is confirmed by the albumartist tag and the artist tag contradicts both (and isn't credited in the albumartist too, e.g. "Remy Holloway with Calvin Brooks & The Pilots"), title/artist come from the filename and the old lyrics are dropped (`corrected_identity`); a beets match agreeing with neither the tags nor the filename is rolled back (`kept_tags`); a `chroma_blind` (fingerprint) match of a file without real tags is checked against its tags only, not its filename. Fingerprinting needs `python3-acoustid` on the Pi (installed 2026-10-29). Filenames alone are not trusted: many library names are `A1 - Title`, `06. Title - Artist` or use `_` for brackets. Bandcamp (`bandcamp_release`/`apply_bandcamp`): when MusicBrainz has no release, the artist's Bandcamp (from MusicBrainz's URL relations; Bandcamp's own search is behind a browser check) gives the album the album tag names, if it lists the track with the same title and length (±2 s); it only adds precision (full date where the tag has that year or nothing, track number/total where missing; FLAC/Ogg `TRACKTOTAL`, which `clean_tags` now keeps) and never its cover. Answers are cached per worker, failures are retried. A track without lyrics gets `[Instrumental]` only when its title says so (`(Instrumental)`, `[Inst.]`; karaoke/off-vocal don't count) or a source flags that exact recording and no source has lyrics for it; marked tracks are not looked up again.
- `tagger_worker.py`: Persistent background worker that imports `bot.py` once and stays in RAM to avoid per-task import overhead on Pi 1.
- `templates/index.html`: library (folder headers link to a folder filter, status chips, selection helpers, queue panel with adaptive polling, rows refresh in place after a job). `templates/edit.html`: tag/cover editor, player, lyrics finder, synced-lyrics preview and timing tools. `templates/_theme.css`: shared styles, pulled in with `{% include %}` so deploying `templates/` is enough.
- `tests/`: `python3 -m unittest discover -s tests` (synthetic audio, fake network, beets stubbed; runs offline on the Pi too).

### Managing the Server
```bash
# Connect via SSH
ssh pi@<pi-ip>

# Preferred: systemd service (installed by `sudo sh ~/webapp/deploy/install.sh`)
sudo systemctl restart musicsync-webapp
journalctl -u musicsync-webapp -f

# Start/Restart server inside tmux
tmux kill-session -t webapp 2>/dev/null
cd /home/pi/webapp
tmux new-session -d -s webapp "bash"
tmux send-keys -t webapp "python3 app.py" Enter

# View live server logs
tmux attach -t webapp
```

> [!CAUTION]
> **Pi 1 Constraints**: Do not run CPU-intensive tasks (such as deep `flac -t` decodes or heavy `ffmpeg` runs) on the Pi while the web app is running. Maxing the single core to 100% starves Flask and causes `ERR_CONNECTION_REFUSED`.

---

## 📱 Android Client (`android-app/`)

### Tech Stack
- **Language**: Kotlin
- **UI**: Jetpack Compose, Material 3
- **Networking/SFTP**: SSHJ (`net.schmizz.sshj`) + BouncyCastle
- **Auth**: app-generated Ed25519 key (`PiConnection.kt`, seed in no-backup storage) + host key pinned after the user confirms its fingerprint in `SettingsScreen.kt`. Pi address/port/user are settings; no passwords.
- **Storage**: Storage Access Framework (SAF / `DocumentFile`) for SD cards, standard `java.io.File` for internal storage.
- **Git Repository**: `android-app/` has its own Git remote (`origin main` pointing to `https://github.com/RainTomorow/music-sync-app.git`).
- **CI/CD**: GitHub Actions automatically builds the debug APK on every push to `main`.

### Key Components
- `MainActivity.kt`:
  - Request permissions (`MANAGE_APP_ALL_FILES_ACCESS_PERMISSION`, Notification, SAF tree picker).
  - Main controls (`PUSH TO PI`, `PULL FROM PI`, `MERGE`).
  - `ConflictScreen`:
    - **Batch Actions**: Quick-toggle buttons for **All Local** and **All Remote** resolution.
    - **Side-by-Side Metadata Cards**: Displays file sizes in MB/KB and exact bytes (e.g. `16.41 MB (17211535 B)`), formatted modification dates (`YYYY-MM-DD HH:mm`), and dynamic **(Newer)** badges on the most recently modified copy.
    - **Unselected Counter**: Shows how many conflict items remain unselected before allowing continuation.
- `SyncEngine.kt`:
  - **Atomic Transfers**: Uploads and downloads write to a `.tmp` file first, only renaming to the final file when 100% complete. Prevents partial/corrupted files from poisoning timestamps.
  - **Remote Directories**: Created with `sftp.mkdirs` (no shell exec), cached per sync.
  - **Sync Manifest**: After each successful sync, `filesDir/sync_manifest_<internal|sd_hash>.tsv` records each file's time/size on both sides. Decision logic is in `SyncPlanner.kt` (pure, unit-tested in `app/src/test`). It enables:
    - **Deletions**: deleted on one side since the last sync → removed on the other after a **Confirm Deletions** screen. Pi deletions move to `Music/.trash` (hidden by the web app). A file edited on the other side is restored, never deleted.
    - **Moves/renames**: same size + mtime under a new path → SFTP/File rename instead of re-transfer (Pi-side moves fall back to download + delete on SAF).
    - **One-sided edits**: MERGE uploads/downloads files changed on only one side; only files changed on both sides are conflicts.
    - **Safety**: sync aborts if either side scans empty while the manifest lists files (unmounted SD / revoked permission). No manifest (first sync after install) means nothing is ever deleted.
  - **Ignored Files**: names starting with `.` (`.trash`, `.nomedia`) and `*.tmp` leftovers are never synced.
  - **Playlist Auto-Translation (`.m3u`/`.m3u8`)**:
    - **Upload**: Strips absolute device paths (`/storage/...`), saving clean relative paths on the Pi.
    - **Download**: Prepends the active local storage root (Internal storage or SD card) to each track line.
    - Playlist conflict checking ignores file size differences and compares only timestamps to prevent path translation length differences from triggering false conflicts.
- `SyncService.kt`: Foreground Service with low-priority notification channel, progress reporting, and a tap-to-open `PendingIntent`.
- `SyncState.kt`: Shared `MutableStateFlow` singletons (`isSyncing`, `logs`, `progress`, `pendingConflicts`, `resolvedConflicts`).

### Building the Android App
- Push to GitHub Actions:
  ```bash
  cd android-app
  git add .
  git commit -m "Description of change"
  git push origin main
  ```
- Or build locally via Gradle:
  ```bash
  cd android-app
  ./gradlew assembleDebug
  ```

---

## 🎧 Android Player (`music-sync-player`, separate repo)

- Private fork of Gramophone (GPL-3.0): `https://github.com/RainTomorow/music-sync-player`. It installs as `com.musicsync.player` ("Gramophone+"). CI builds the APK on every push to `main` and publishes it to the `latest` release.
- **Shares matching logic with this repo:** its `autotag` module is a Kotlin port of `lyrics.py` and the album/cover rules in `bot.py`. A parity fixture generated from `lyrics.py` must match exactly. When matching changes here, port the change and regenerate the fixture there.
- Writes the same tags as `manual_tagger.py`: Vorbis `LYRICS`, ID3 `USLT`, MP4 `©lyr`, track and disc as `n/total`.
- Adds: a black theme, a tag editor, online auto-fill and batch "fill missing", bit-perfect USB DAC output (Android 14+), and live `.m3u` sync. Playlists that music-sync rewrites are picked up when the app comes to the foreground.

## 🪟 Windows Client (`windows-app/`)

- **Go** port of the Android sync app; single `MusicSync.exe`; UI opens as an Edge `--inprivate --app` window (falls back to the default browser); the app exits on the page's `pagehide` beacon (`/api/bye`) or after 3 idle minutes. Never use `--user-data-dir`: Edge silently signs that profile into the user's Microsoft account. Don't add embedded-browser libs like go-webview2: its in-memory DLL loader (go-winloader) made Defender flag the exe as Wacatac!ml. Own Git repo: `https://github.com/RainTomorow/music-sync-windows` (private).
- **No local Go toolchain**: GitHub Actions (`windows-latest`) runs `go mod tidy`, `go vet`, `go test`, build, then updates the `latest` release → download: `https://github.com/RainTomorow/music-sync-windows/releases/download/latest/MusicSync.exe`.
- `planner.go` mirrors `SyncPlanner.kt` (same tests) — change both together. Auth = SSH key + `known_hosts` check (no passwords). Settings/manifests/log in `%APPDATA%\MusicSync\`. Deletions go to `.trash` on both sides. `SD Playlists` is ignored by default.
- UI is `web/index.html` served from `127.0.0.1:<random>` with a per-launch token (`server.go`).

---

## Development & Debugging Tips

1. **Powershell Execution**: When running commands in Windows PowerShell, avoid bash-style chaining (`&&`) or nested double-quotes. Use semicolons or write dedicated python helper scripts.
2. **Sub-repo Git Structure**: Remember that `android-app/` has its own `.git` directory. Commits for the Android app must be made and pushed from inside `android-app/`.
3. **M3U Drift & Differences**: Keep in mind that SD cards often use FAT32 / exFAT which rounds modification timestamps to 2-second intervals. `kotlin.math.abs(localTime - remoteTime) > 2L` is required to avoid perpetual sync loops.
4. **Relative Path Consistency**: Both local and remote file paths are stored and resolved relative to their respective `Music/` root directories (e.g. `Rock/song.flac`). Stray files in the root folder will be tracked as root files, not subfolder files.
