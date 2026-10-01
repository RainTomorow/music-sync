# Music Sync App

A comprehensive music synchronization and metadata tagging system designed for a Raspberry Pi acting as a home media server, paired with an Android client for on-the-go synchronization.

## Features

1. **Flask Web Dashboard**: A lightweight web interface to view the library and check if tracks have album art and lyrics.
2. **Manual Tagger**: A built-in web tool for directly editing ID3 (MP3) and Vorbis (FLAC) tags, including lyrics and album art.
3. **Android Client**: An Android app with a Foreground Service that syncs files over SFTP, complete with persistent notification progress bars.
4. **Automated Enrichment**: (Optional via earlier scripts) Uses Beets, LRCLib, and MusicBrainz to automatically tag music.

## Project Structure

- `app.py`: The main Flask server application.
- `manual_tagger.py`: Core utility functions to interact directly with ID3 and Vorbis tags using `mutagen`.
- `templates/`: HTML templates for the Flask application (`index.html` for the dashboard, `edit.html` for the tagger).
- `android-app/`: Full Android Studio project for the Android sync client (Kotlin/Jetpack Compose).

## Setup on Raspberry Pi

1. Connect to the Pi via SSH:
   ```bash
   ssh pi@<pi-ip>
   # Password: <your-password>
   ```

2. Place these files in `/home/pi/webapp`:
   - `app.py`
   - `manual_tagger.py`
   - `templates/index.html`
   - `templates/edit.html`

3. Ensure dependencies are installed:
   ```bash
   pip3 install flask mutagen pillow
   ```
   (`pillow` is optional but recommended — without it cover uploads are stored as-is with only type/size checks; with it they are validated and normalized to square max-1000px JPEG/PNG.)

4. Start the server (using tmux or nohup to keep it running):
   ```bash
   cd /home/pi/webapp
   tmux new-session -d -s webapp "python3 app.py"
   ```

5. Access the web interface at `http://<pi-ip>:5000`.

## Architecture Notes

- The Flask app must run with `debug=False` on the Pi to prevent the Werkzeug reloader from spawning double processes and hanging the system.
- `manual_tagger.py` bypasses all heavy machine learning and bot dependencies to ensure the web dashboard can load instantly even on constrained hardware like a Raspberry Pi 1.

## Sync App

The Android App allows for a two-way sync (Push/Pull/Merge) over SFTP to the Pi. Import the `android-app` folder into Android Studio to build the APK.
