# Music Sync App

A music synchronization and metadata tagging system for a Raspberry Pi 1 acting as a home media server, paired with Android and Windows clients for syncing.

## Features

1. **Library dashboard** (`app.py`, port 4700): search by filename/tags, filters for album art and synced/plain lyrics, per-folder views, library stats with one-click "missing art / no lyrics / plain only / instrumental" filters, bulk selection helpers and track deletion.
2. **Tagger queue**: run the tagger on one or many tracks. One persistent, low-priority worker processes them sequentially with a live log, and finished rows refresh in place.
3. **Editor** (`/edit`): title, artist, album, album artist, year, track, disc, genre and lyrics; cover upload; an in-browser player; a **lyrics finder** (LRCLIB, NetEase, Genius) that shows every candidate with its match score and why the others were rejected; a live synced-lyrics preview (click a line to seek) with ±0.5 s shift and "stamp line" tools for fixing timing.
4. **Automated enrichment** (`bot.py` + `lyrics.py`): beets/MusicBrainz tagging, original-release album and year, cover art (iTunes, Deezer, Cover Art Archive) and verified lyrics.
5. **Sync clients**: `android-app/` (Kotlin, SFTP foreground service) and `windows-app/` (Go) submodules with two-way Push/Pull/Merge.

## How lyrics are matched

- Sources, in order: **LRCLIB** (synced + plain, exact signature lookup first), **NetEase** (synced), **Genius** (plain). The search stops at the first verified synced result.
- Every result is scored on title, artist, duration and album. Matching is Unicode-aware (Cyrillic, CJK, Greek, accents) and compares Cyrillic to Latin by transliteration (`Зима` = `Zima`). Noise such as `feat.`, `(Official Video)` or `- Remastered 2011` is ignored. Prefix-only (`Love` vs `Love Story`) and shared-word (`The Beatles` vs `The Rolling Stones`) matches are rejected.
- Synced lyrics must come from a recording of the same length (±4 s) and must not run past the end of the track; otherwise they can only be used as plain text.
- Live, remix, karaoke and instrumental versions, Genius translation pages and lyrics written in a different script than the title are rejected.
- Existing synced lyrics are never replaced; existing plain lyrics are only upgraded to synced ones.
- A track with no lyrics is marked instrumental (`[Instrumental]` in the lyrics tag) only when its title says so, such as `(Instrumental)` or `[Inst.]` (karaoke and off-vocal versions don't count), or when a source flags that exact recording as instrumental (same length, exact title and artist, not from an instrumental or karaoke release) and no source has lyrics for it. The library lists marked tracks as Instrumental instead of No lyrics, and the tagger doesn't search for them again. The editor's ♪ Instrumental button marks a track by hand.

## Project Structure

- `app.py`: Flask dashboard and JSON API; supervises the tagger worker.
- `manual_tagger.py`: lightweight Mutagen layer (tags, covers, library status) for FLAC, MP3 and M4A.
- `lyrics.py`: multi-source lyrics lookup and matching (requests + stdlib only).
- `bot.py`: the tagging pipeline (beets passes, MusicBrainz, cover art, lyrics).
- `tagger_worker.py`: persistent worker that imports `bot.py` once and processes jobs from the dashboard.
- `templates/`: `index.html` (library), `edit.html` (editor), `_theme.css` (shared styles).
- `deploy/`: systemd unit + installer (also sets up earlyoom).
- `tests/`: unit and integration tests (no network or beets needed).
- `android-app/`, `windows-app/`: sync clients (git submodules).

## Setup on Raspberry Pi

1. Connect to the Pi via SSH:
   ```bash
   ssh pi@<pi-ip>
   ```

2. Copy into `/home/pi/webapp`:
   - `app.py`, `manual_tagger.py`, `lyrics.py`, `bot.py`, `tagger_worker.py`
   - `templates/` (`index.html`, `edit.html`, `_theme.css`)
   - `deploy/` (optional, for the systemd service)

   ```bash
   rsync -av app.py manual_tagger.py lyrics.py bot.py tagger_worker.py templates deploy \
       pi@<pi-ip>:/home/pi/webapp/
   ```

3. Install dependencies:
   ```bash
   pip3 install flask mutagen pillow requests
   sudo apt-get install -y beets
   # fpcalc (Chromaprint) ships with Raspberry Pi OS at /usr/bin/fpcalc
   ```
   `pillow` is optional for the dashboard (without it, cover uploads are stored as-is after type/size checks) but required by the tagger. `beets` enables MusicBrainz matching; without it the pipeline falls back to the existing embedded tags plus the lyrics/art lookup.

4. Run it as a service (starts on boot, restarts on crash, installs earlyoom):
   ```bash
   sudo sh ~/webapp/deploy/install.sh
   journalctl -u musicsync-webapp -f
   ```
   Or manually: `cd ~/webapp && python3 app.py`.

5. Open `http://<pi-ip>:4700`.

## Tests

```bash
python3 -m unittest discover -s tests
```

The suite uses synthetic audio files and a fake network layer, so it runs offline in about a second, on the Pi as well.

## Architecture Notes

- The Flask app must run with `debug=False` on the Pi to prevent the Werkzeug reloader from spawning double processes and hanging the system.
- `manual_tagger.py` avoids heavy dependencies so the dashboard loads instantly on a Raspberry Pi 1; `lyrics.py` is only imported when the editor's lyrics finder is used.
- `tagger_worker.py` is a persistent subprocess that imports the heavy tagger (`bot.py`) once and stays resident in RAM, so queued files don't each pay the Pi's import cost. Flask supervises it (restarts on crash/cancel), runs it under `nice`/`ionice`, and streams its log into each job. It exits after 10 idle minutes to free RAM.
- Run Tagger processes one file at a time (the pipeline uses a shared `bot_work/` dir); extra files wait `queued` and run sequentially.
- The browser polls cheaply: idle queue polls return `{"unchanged": true}` and job logs are fetched incrementally (`?since=`), so an open tab costs the Pi almost nothing.

## Sync App

The Android App allows for a two-way sync (Push/Pull/Merge) over SFTP to the Pi. Import the `android-app` folder into Android Studio to build the APK.
