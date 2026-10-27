import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="musicsync_test_"))
os.environ["HOME"] = str(TMP / "home")
os.environ["MUSIC_DIR"] = str(TMP / "Music")
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fixtures as F  # noqa: E402

try:
    import app as A  # noqa: E402
except ImportError as exc:
    A = None
    SKIP = str(exc)


def build_library(root: Path):
    shutil.rmtree(root, ignore_errors=True)
    for d in ("Rock/Live", "Rock & Roll", ".trash", "_playlists"):
        (root / d).mkdir(parents=True, exist_ok=True)
    art = F.jpeg()
    F.make_flac(root / "Rock/a synced.flac", 200, title="Synced", artist="Band", album="LP", lyrics=F.SYNCED, picture=art)
    F.make_flac(root / "Rock/b plain.flac", 200, title="Plain", artist="Band", album="LP", lyrics=F.PLAIN)
    F.make_flac(root / "Rock/Live/c.flac", 200, title="Live one", artist="Band")
    F.make_flac(root / "Rock/z empty.flac", 200, title="Empty", artist="Band", lyrics="  ")
    F.make_mp3(root / "Rock/d lrc.mp3", title="LRC in USLT", artist="Other", uslt=F.SYNCED, picture=art)
    F.make_mp3(root / "Rock/e empty.mp3", title="Empty USLT", artist="Other", uslt="")
    F.make_mp3(root / "Rock & Roll/f \"q\".mp3", title="Ampersand", artist="Simon & Garfunkel")
    F.make_flac(root / ".trash/hidden.flac", 10, title="Hidden")
    F.make_mp3(root / "_playlists/hidden.mp3", title="Hidden")
    (root / "Rock/broken.flac").write_bytes(b"not a flac")
    (root / "notes.txt").write_text("x")


@unittest.skipIf(A is None, "flask/mutagen missing")
class WebApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        A.TAG_WORKER_SCRIPT = str(HERE / "fake_worker.py")
        A._LOW_PRIORITY_PREFIX = []
        cls.captured = {}
        original = A.render_template

        def spy(name, **ctx):
            cls.captured.update(ctx)
            return original(name, **ctx)
        A.render_template = spy

    @classmethod
    def tearDownClass(cls):
        with A.TAG_LOCK:
            proc = A.WORKER.get("proc")
            A.WORKER["proc"] = None
        if proc:
            proc.kill()
            proc.wait()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        with A.TAG_LOCK:
            proc = A.WORKER.get("proc")
            A.WORKER.update(proc=None, current=None, warming=False, early=[])
            A.TAG_JOBS.clear()
        if proc:
            proc.kill()
            proc.wait()
        build_library(A.MUSIC_DIR)
        A._invalidate_scan()
        A.META_CACHE.clear()
        self.client = A.app.test_client()

    def index(self, qs=""):
        self.captured.clear()
        r = self.client.get("/" + qs)
        self.assertEqual(r.status_code, 200)
        return {f["rel_path"]: f for f in self.captured["files"]}

    def test_library_listing_and_status(self):
        files = self.index()
        self.assertNotIn(".trash/hidden.flac", files)
        self.assertNotIn("_playlists/hidden.mp3", files)
        st = {k: (v["status"]["has_art"], v["status"]["has_synced_lyrics"], v["status"]["has_unsynced_lyrics"])
              for k, v in files.items()}
        self.assertEqual(st["Rock/a synced.flac"], (True, True, False))
        self.assertEqual(st["Rock/b plain.flac"], (False, False, True))
        self.assertEqual(st["Rock/d lrc.mp3"], (True, True, False))
        self.assertEqual(st["Rock/e empty.mp3"], (False, False, False))
        self.assertEqual(st["Rock/z empty.flac"], (False, False, False))
        self.assertEqual(st["Rock/broken.flac"], (False, False, False))
        dirs = [f["dir"] for f in files.values()]
        self.assertEqual(dirs, sorted(dirs, key=str.lower), "folders must stay grouped")
        self.assertEqual(self.captured["stats"]["total"], len(files))

    def test_filters_search_and_folder(self):
        self.assertEqual(set(self.index("?synced=no&plain=no&dir=Rock")),
                         {"Rock/Live/c.flac", "Rock/z empty.flac", "Rock/e empty.mp3", "Rock/broken.flac"})
        self.assertEqual(set(self.index("?q=simon")), {'Rock & Roll/f "q".mp3'})
        self.assertEqual(set(self.index("?art=yes")), {"Rock/a synced.flac", "Rock/d lrc.mp3"})
        self.assertEqual(set(self.index("?dir=Rock/Live")), {"Rock/Live/c.flac"})
        self.index("?q=band&page=7&art=no")
        self.assertEqual(self.captured["page"], 1)
        self.assertEqual(self.captured["link"](page=2), "/?q=band&art=no&page=2")
        self.assertEqual(self.captured["link"](q="", art="", page=1), "/")

    def test_instrumental_tracks(self):
        F.make_flac(A.MUSIC_DIR / "Rock/g inst.flac", 200, title="Inst", artist="Band", lyrics="[Instrumental]")
        F.make_mp3(A.MUSIC_DIR / "Rock/h inst.mp3", title="Inst", artist="Other", uslt="Instrumental")
        A._invalidate_scan()
        files = self.index()
        for rel in ("Rock/g inst.flac", "Rock/h inst.mp3"):
            self.assertEqual(files[rel]["flags"], "0001")
        self.assertIn("♪ Instrumental", A.BADGES["0001"])
        self.assertNotIn("Plain", A.BADGES["0001"])
        self.assertEqual((self.captured["stats"]["instrumental"], self.captured["stats"]["no_lyrics"]), (2, 5))
        self.assertEqual(set(self.index("?inst=yes")), {"Rock/g inst.flac", "Rock/h inst.mp3"})
        self.assertNotIn("Rock/g inst.flac", self.index("?synced=no&plain=no&inst=no"))
        self.assertTrue(self.client.get("/api/track?path=Rock/g%20inst.flac").get_json()["status"]["instrumental"])

    def test_cache_saved_before_the_instrumental_status(self):
        old = {"a.flac": {"mtime": 1, "status": {"has_art": True, "has_synced_lyrics": True,
                                                 "has_unsynced_lyrics": False}, "tags": {}},
               "b.flac": {"mtime": 1, "status": {"has_art": False, "has_synced_lyrics": False,
                                                 "has_unsynced_lyrics": True}, "tags": {}}}
        A.META_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        A.META_CACHE_FILE.write_text(json.dumps(old), encoding="utf-8")
        self.addCleanup(A.META_CACHE_FILE.unlink)
        A._load_meta_cache()
        self.assertEqual(set(A.META_CACHE), {"a.flac"}, "plain-lyrics entries may be [Instrumental] ones")
        self.assertFalse(A.META_CACHE["a.flac"]["status"]["instrumental"])

    def test_page_renders_special_paths_safely(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('data-path="Rock &amp; Roll/f &#34;q&#34;.mp3"', html)
        edit = self.client.get("/edit", query_string={"path": 'Rock & Roll/f "q".mp3'}).get_data(as_text=True)
        self.assertIn('const path = "Rock \\u0026 Roll/f \\"q\\".mp3";', edit)

    def test_tags_read_write(self):
        r = self.client.get("/api/tags", query_string={"path": "Rock/b plain.flac"})
        self.assertEqual(r.get_json()["lyrics"], F.PLAIN)
        body = {"path": "Rock/d lrc.mp3", "title": "T", "artist": "A", "album": "B", "lyrics": "x\ny",
                "albumartist": "AA", "date": "1999", "tracknumber": "3/12", "discnumber": "1", "genre": "Rock"}
        self.assertEqual(self.client.post("/api/tags", json=body).get_json(), {"success": True})
        got = self.client.get("/api/tags", query_string={"path": "Rock/d lrc.mp3"}).get_json()
        self.assertEqual({k: got[k] for k in body if k != "path"}, {k: v for k, v in body.items() if k != "path"})
        self.client.post("/api/tags", json={"path": "Rock/d lrc.mp3", "title": "T", "genre": ""})
        got = self.client.get("/api/tags", query_string={"path": "Rock/d lrc.mp3"}).get_json()
        self.assertEqual((got["genre"], got["date"], got["artist"]), ("", "1999", ""))
        r = self.client.post("/api/tags", json={"path": "Rock/b plain.flac", "tracknumber": "x"})
        self.assertEqual(r.status_code, 400)

    def test_path_validation(self):
        self.assertEqual(self.client.get("/api/tags").status_code, 400)
        for bad in ("../home", "Rock/../../x.flac", "notes.txt", "missing.flac"):
            self.assertEqual(self.client.get("/api/tags", query_string={"path": bad}).status_code, 404, bad)
            self.assertEqual(self.client.post("/api/delete", json={"path": bad}).status_code, 404, bad)
            self.assertEqual(self.client.get("/api/audio", query_string={"path": bad}).status_code, 404, bad)

    def test_covers_and_thumbnails(self):
        r = self.client.get("/api/cover", query_string={"path": "Rock/a synced.flac", "thumb": "1"})
        self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
        self.assertEqual(self.client.get("/api/cover", query_string={"path": "Rock/b plain.flac"}).status_code, 404)
        self.assertEqual(self.client.get("/api/cover", query_string={"path": "Rock/broken.flac", "thumb": "1"}).status_code, 404)
        r = self.client.post("/api/cover", query_string={"path": "Rock/b plain.flac"},
                             data={"file": (io.BytesIO(F.jpeg(1200)), "c.jpg", "image/jpeg")},
                             content_type="multipart/form-data")
        self.assertEqual(r.get_json(), {"success": True})
        self.assertTrue(self.client.get("/api/track", query_string={"path": "Rock/b plain.flac"}).get_json()["status"]["has_art"])

    def test_audio_supports_range_requests(self):
        r = self.client.get("/api/audio", query_string={"path": "Rock/d lrc.mp3"}, headers={"Range": "bytes=0-99"})
        self.assertEqual((r.status_code, r.mimetype, len(r.data)), (206, "audio/mpeg", 100))

    def test_delete(self):
        self.index()
        r = self.client.post("/api/delete", json={"path": "Rock/b plain.flac"})
        self.assertEqual(r.get_json(), {"success": True})
        self.assertNotIn("Rock/b plain.flac", self.index())

    def wait(self, job_id, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            s = self.client.get("/api/tag/status", query_string={"job_id": job_id}).get_json()
            if s["done"]:
                return s
            time.sleep(0.05)
        self.fail("job did not finish")

    def wait_running(self, job_id, timeout=20):
        # Starting the worker takes well over 0.5 s on a Pi 1, so poll instead of sleeping.
        end = time.time() + timeout
        while time.time() < end:
            s = self.client.get("/api/tag/status", query_string={"job_id": job_id}).get_json()
            if s["state"] == "running":
                return s
            self.assertFalse(s["done"], "job finished before it was seen running")
            time.sleep(0.05)
        self.fail("job did not start")

    def test_tag_jobs(self):
        job = self.client.post("/api/tag", json={"path": "Rock/a synced.flac"}).get_json()
        done = self.wait(job["job_id"])
        self.assertEqual(done["state"], "done")
        self.assertNotIn("Sending event", done["log"])
        self.assertTrue(done["log"].endswith("Finished successfully. Reload the library to see updates."))
        part = self.client.get("/api/tag/status", query_string={"job_id": job["job_id"], "since": 3}).get_json()
        self.assertEqual(part["log"], "\n".join(done["log"].split("\n")[3:]))
        self.assertEqual(part["next"], len(done["log"].split("\n")))

        jobs = self.client.get("/api/tag/jobs").get_json()
        idle = self.client.get("/api/tag/jobs", query_string={"v": jobs["version"]}).get_json()
        self.assertEqual(idle, {"unchanged": True, "version": jobs["version"]})

        legacy = self.client.post("/tag", json={"path": "Rock/b plain.flac"}).get_json()
        self.assertEqual(self.wait(legacy["job_id"])["state"], "done")
        self.assertEqual(self.client.post("/api/tag", json={"path": "nope.flac"}).status_code, 404)
        self.assertEqual(self.client.get("/api/tag/status", query_string={"job_id": "zzz"}).status_code, 404)

    def test_cancel_and_failures(self):
        shutil.copy(A.MUSIC_DIR / "Rock/b plain.flac", A.MUSIC_DIR / "Rock/SLOW.flac")
        shutil.copy(A.MUSIC_DIR / "Rock/b plain.flac", A.MUSIC_DIR / "Rock/FAIL.flac")
        slow = self.client.post("/api/tag", json={"path": "Rock/SLOW.flac"}).get_json()
        fail = self.client.post("/api/tag", json={"path": "Rock/FAIL.flac"}).get_json()
        extra = self.client.post("/api/tag", json={"path": "Rock/b plain.flac"}).get_json()
        self.assertEqual((fail["state"], extra["position"] - fail["position"]), ("queued", 1))
        self.wait_running(slow["job_id"])
        r = self.client.post("/api/tag/cancel", json={"job_id": extra["job_id"]}).get_json()
        self.assertEqual(r["state"], "cancelled")
        r = self.client.post("/api/tag/cancel", json={"job_id": slow["job_id"]}).get_json()
        self.assertTrue(r.get("cancelling"))
        self.assertEqual(self.wait(slow["job_id"])["state"], "cancelled")
        failed = self.wait(fail["job_id"])
        self.assertEqual((failed["state"], failed["returncode"]), ("error", 1))
        self.assertEqual(self.client.post("/api/tag/cancel", json={"job_id": fail["job_id"]}).status_code, 400)
        cleared = self.client.post("/api/tag/clear").get_json()["cleared"]
        self.assertGreaterEqual(cleared, 3)
        self.assertEqual(self.client.get("/api/tag/jobs").get_json()["finished"], 0)

    def test_lyrics_search_endpoint(self):
        import lyrics
        from test_lyrics import FakeWeb, lrc_item
        original = lyrics._get
        # The fixture's synced lyrics end at 3:30, past this 3:20 file: offered as plain only.
        lyrics._get = FakeWeb({lyrics.LRCLIB_SEARCH: [lrc_item(1, "Band", "Plain", 200.0), lrc_item(2, "Nope", "Plain", 200.0)]})
        try:
            r = self.client.post("/api/lyrics/search", json={"path": "Rock/b plain.flac"}).get_json()
        finally:
            lyrics._get = original
        self.assertEqual(r["query"]["duration"], 200.0)
        self.assertEqual([(c["artist"], c["kind"]) for c in r["candidates"]], [("Band", "plain")])
        self.assertIn("past the end", r["candidates"][0]["reasons"][0])
        self.assertTrue(any(c["artist"] == "Nope" for c in r["rejected"]))


if __name__ == "__main__":
    unittest.main()
