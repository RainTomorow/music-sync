import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fixtures as F  # noqa: E402

try:
    import bot  # noqa: E402
    import lyrics  # noqa: E402
    from manual_tagger import check_enrichment, read_tags  # noqa: E402
except ImportError as exc:  # PIL/requests missing on a dashboard-only install
    bot = None
    SKIP = str(exc)

CYR_SYNCED = "[00:12.30]Тёплое место\n[00:15.00]Но улицы ждут\n[00:19.80]Отпечатков наших ног"


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload
        self.content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if isinstance(self.payload, bytes):
            raise ValueError("binary")
        return self.payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.headers = {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append(url)
        for prefix, handler in self.routes.items():
            if url.startswith(prefix):
                payload = handler(params or {}) if callable(handler) else handler
                return FakeResponse(200, payload) if payload is not None else FakeResponse(404, {})
        return FakeResponse(404, {})


@unittest.skipIf(bot is None, "pipeline deps missing")
class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = self.tmp / "work"
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        self.addCleanup(setattr, bot, "COVERS_DIR", bot.COVERS_DIR)
        bot.COVERS_DIR = self.tmp / "covers"
        bot.COVERS_DIR.mkdir()
        # Never run real beets (it would query MusicBrainz): every pass leaves the
        # files in place, so the pipeline takes its manual_fallback route.
        self.beets_writes = []
        for name, fake in (("run_beets_pass", self.fake_pass), ("run_beets_write", self.fake_write)):
            self.addCleanup(setattr, bot, name, getattr(bot, name))
            setattr(bot, name, fake)
        self.pass_result = None

    async def fake_pass(self, config_path, in_dir, verbose=False):
        if self.pass_result is None:
            return "", "", 1
        out_dir = self.work / "processed"
        for f in bot.get_audio_files(in_dir):
            f.rename(out_dir / f.name)
        return self.pass_result

    async def fake_write(self, config_path):
        self.beets_writes.append(config_path)
        return "", "", 0

    def web(self, routes):
        fake = FakeSession(routes)
        for mod, name in ((bot, "http"), (lyrics, "session")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, lambda: fake)
        return fake

    def run_pipeline(self, name, expect_pass="manual_fallback"):
        result = asyncio.run(bot.run_tagging_pipeline(self.work, original_filename=name))
        self.assertEqual(result["matched_pass"], expect_pass)
        self.assertEqual(len(result["processed_files"]), 1)
        return result["processed_files"][0], result["log"]

    def test_cyrillic_track_gets_album_cover_and_synced_lyrics(self):
        F.make_flac(self.work / "incoming" / "Ночная смена.flac", 285.0, artist="Зима", title="Ночная смена")
        recordings = {"recordings": [
            {"score": 100, "title": "Ночная смена", "length": 285000, "releases": [
                {"status": "Official", "release-group": {"id": "rg-1988", "title": "Ночная смена",
                                                         "primary-type": "Album", "first-release-date": "1988-01-01"}}]},
            {"score": 80, "title": "Звезда по имени Солнце", "length": 225000, "releases": [
                {"status": "Official", "release-group": {"id": "rg-1987", "title": "Ночь",
                                                         "primary-type": "Album", "first-release-date": "1986"}}]},
        ]}
        cover = F.jpeg(600, (10, 120, 200))
        web = self.web({
            "https://musicbrainz.org/ws/2/recording/": recordings,
            "https://itunes.apple.com/search": lambda p: {"results": [
                {"collectionName": "Ночная смена", "artistName": "Зима",
                 "artworkUrl100": "https://img.example/100x100bb.jpg"}]} if p.get("entity") == "album" else {"results": []},
            "https://img.example/600x600bb.jpg": cover,
            "https://api.deezer.com/": {"data": []},
            lyrics.LRCLIB_SEARCH: [{"id": 5, "trackName": "Ночная смена", "artistName": "Зима", "albumName": "Ночная смена",
                                    "duration": 285.0, "instrumental": False, "syncedLyrics": CYR_SYNCED,
                                    "plainLyrics": None}],
        })
        final, log = self.run_pipeline("Ночная смена.flac")
        tags = read_tags(str(final))
        self.assertEqual((tags["album"], tags["date"]), ("Ночная смена", "1988"))
        self.assertEqual(tags["lyrics"], CYR_SYNCED)
        self.assertEqual(check_enrichment(final), {"has_art": True, "has_synced_lyrics": True,
                                                   "has_unsynced_lyrics": False})
        self.assertIn("[lyrics_fallback] found SYNCED via lrclib", log)
        self.assertNotIn("https://api.deezer.com/search", web.urls)
        self.assertFalse(any(u.startswith("https://coverartarchive.org/") for u in web.urls))

    def test_mp3_with_synced_lyrics_is_not_looked_up_again(self):
        F.make_mp3(self.work / "incoming" / "song.mp3", title="Song", artist="Artist", uslt=F.SYNCED)
        web = self.web({})
        final, _log = self.run_pipeline("song.mp3")
        self.assertFalse(any("lrclib" in u or "163.com" in u or "genius" in u for u in web.urls))
        self.assertEqual(read_tags(str(final))["lyrics"], F.SYNCED)

    def test_beet_write_only_reruns_after_a_failed_import_write(self):
        F.make_flac(self.work / "incoming" / "a.flac", 200, artist="Band", title="Track")
        self.web({})
        self.pass_result = ("", "", 0)
        _final, log = self.run_pipeline("a.flac", expect_pass="hybrid")
        self.assertEqual(self.beets_writes, [])
        self.assertIn("[write] skipped", log)

        shutil.rmtree(self.work)
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        F.make_flac(self.work / "incoming" / "a.flac", 200, artist="Band", title="Track")
        self.pass_result = ("", "error writing /x/a.flac: Permission denied", 0)
        self.run_pipeline("a.flac", expect_pass="hybrid")
        self.assertEqual(len(self.beets_writes), 1)

    def test_malformed_store_results_do_not_fail_the_job(self):
        self.web({
            "https://musicbrainz.org/ws/2/recording/": {"recordings": [
                {"score": 100, "title": "Track", "releases": [
                    {"status": "Official", "release-group": {"id": "rg", "title": "LP", "primary-type": "Album",
                                                             "first-release-date": "2001"}}]}]},
            "https://itunes.apple.com/search": {"results": ["junk", {"artistName": 5, "trackName": None}, None]},
            "https://api.deezer.com/": {"data": [{"artist": "not a dict", "album": 3}]},
        })
        data = bot.fetch_original_release_data("Band", "Track", duration=200.0)
        self.assertEqual((data["album"], data["year"], data["image_data"]), ("LP", "2001", None))

    def test_fuzzy_store_match_prefers_exact_release_group_cover(self):
        F.make_flac(self.work / "incoming" / "a.flac", 200.0, artist="Band", title="Track")
        caa = F.jpeg(500, (0, 200, 0))
        web = self.web({
            "https://musicbrainz.org/ws/2/recording/": {"recordings": [
                {"score": 100, "title": "Track", "length": 200000, "releases": [
                    {"status": "Official", "release-group": {"id": "rg-x", "title": "Album",
                                                             "primary-type": "Album", "first-release-date": "2001"}}]}]},
            "https://itunes.apple.com/search": lambda p: {"results": [
                {"collectionName": "Album II", "artistName": "Band", "artworkUrl100": "https://img.example/100x100bb.jpg",
                 "trackName": "Other Song"}]},
            "https://img.example/": F.jpeg(600, (255, 0, 0)),
            "https://coverartarchive.org/release-group/rg-x/front-500": caa,
        })
        final, log = self.run_pipeline("a.flac")
        from manual_tagger import get_cover
        data, _mime = get_cover(str(final))
        from PIL import Image
        import io
        self.assertEqual(Image.open(io.BytesIO(data)).convert("RGB").getpixel((5, 5))[1] > 150, True)
        self.assertIn("[art_override] forced original cover art", log)
        self.assertIn("https://coverartarchive.org/release-group/rg-x/front-500", web.urls)


if __name__ == "__main__":
    unittest.main()
