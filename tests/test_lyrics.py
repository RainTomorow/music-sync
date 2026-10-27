import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lyrics as L  # noqa: E402

SYNCED = "[00:12.30]First line\n[00:15.00]Second line\n[00:19.80]Third line\n[03:30.00]Last line"
PLAIN = "First line\nSecond line\nThird line\nLast line"


def lrc_item(id_, artist, title, duration, synced=SYNCED, plain=PLAIN, album="", instrumental=False):
    return {"id": id_, "trackName": title, "artistName": artist, "albumName": album,
            "duration": duration, "instrumental": instrumental,
            "syncedLyrics": synced, "plainLyrics": plain}


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self):
        if isinstance(self.payload, str):
            raise ValueError("not json")
        return self.payload


class FakeWeb:
    """Routes lyrics._get by URL; handlers get params and return a payload or None."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {})))
        for prefix, handler in self.routes.items():
            if url.startswith(prefix):
                payload = handler(params or {}) if callable(handler) else handler
                return None if payload is None else FakeResponse(payload)
        return None

    def count(self, prefix):
        return sum(1 for url, _ in self.calls if url.startswith(prefix))


class WebTestCase(unittest.TestCase):
    def use(self, routes):
        web = FakeWeb(routes)
        original = L._get
        L._get = web
        self.addCleanup(setattr, L, "_get", original)
        return web


class TextMatching(unittest.TestCase):
    def test_scripts_survive_normalization(self):
        self.assertEqual(L.compact("Ночная смена"), "ночнаясмена")
        self.assertEqual(L.compact("Beyoncé"), "beyonce")
        self.assertEqual(L.similarity("風の歌", "風の歌"), 1.0)
        self.assertEqual(L.similarity("Ελλάδα", "ελλαδα"), 1.0)

    def test_cyrillic_matches_transliteration(self):
        self.assertEqual(L.artist_similarity("Зима", "Zima"), 1.0)
        self.assertGreaterEqual(L.title_similarity("Ночная смена", "Nochnaya smena"), 0.95)
        self.assertGreaterEqual(L.artist_similarity("Мой Шоколадный", "Moy Shokoladnyy"), 0.9)
        self.assertEqual(L.artist_similarity("Zima", "Зима (Zima)"), 1.0)
        self.assertEqual(L.artist_similarity("Зима", "Зима (Zima)"), 1.0)
        self.assertGreaterEqual(L.artist_similarity("Artist", "Artist (feat. Someone)"), 0.9)

    def test_titles_need_more_than_a_shared_prefix(self):
        self.assertLess(L.title_similarity("Love", "Love Story"), L.TITLE_MIN)
        self.assertLess(L.title_similarity("Run", "Runaway"), L.TITLE_MIN)
        self.assertLess(L.title_similarity("Hey Jude", "Hey Dude"), L.TITLE_MIN)

    def test_titles_ignore_noise_and_punctuation(self):
        for a, b in [("Hey Jude", "Hey Jude - Remastered 2015"), ("Don't Stop Me Now", "Dont Stop Me Now"),
                     ("Song", "Song (feat. X) [Official Video]"), ("Mr. Brightside", "Mr Brightside"),
                     ("Satisfaction", "(I Can't Get No) Satisfaction")]:
            self.assertEqual(L.title_similarity(a, b), 1.0, (a, b))

    def test_artists_need_a_real_name_match(self):
        self.assertLess(L.artist_similarity("The Beatles", "The Rolling Stones"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("Pink Lantern", "P!nk"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("Eve", "Steve Wonder"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("Simon & Garfunkel", "Paul Simon"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("AC/DC", "AC"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("The Kooks", "The Hooks"), L.ARTIST_MIN)
        self.assertLess(L.artist_similarity("Artist X", "Artist Y"), L.ARTIST_MIN)
        self.assertEqual(L._artist_parts("Malcolm X")[1], ["malcolm x"])
        self.assertGreaterEqual(L.artist_similarity("Artist A", "Artist A x Artist B"), 0.9)

    def test_artist_credit_variants(self):
        self.assertEqual(L.artist_similarity("The Beatles", "Beatles"), 1.0)
        self.assertEqual(L.artist_similarity("AC/DC", "AC DC"), 1.0)
        self.assertGreaterEqual(L.artist_similarity("Ke$ha", "Kesha"), L.ARTIST_MIN)
        self.assertGreaterEqual(L.artist_similarity("P!nk", "Pink"), L.ARTIST_MIN)
        self.assertGreaterEqual(L.artist_similarity("DJ Tiësto", "Tiesto"), L.ARTIST_MIN)
        self.assertGreaterEqual(L.artist_similarity("Artist A feat. B", "Artist A"), 0.9)
        self.assertGreaterEqual(L.artist_similarity("Artist A", "Artist A & Someone Else"), 0.9)
        self.assertGreaterEqual(L.artist_similarity("Florence + the Machine", "Florence and The Machine"), 0.9)

    def test_version_markers(self):
        self.assertEqual(L.version_markers("Song (Live at Wembley)"), {"live"})
        self.assertEqual(L.version_markers("Song - RMX"), {"remix"})
        self.assertIn("instrumental", L.version_markers("Song (Karaoke Version)"))
        self.assertEqual(L.version_markers("Live Forever"), set())
        self.assertEqual(L.version_markers("Song (Remastered 2011)"), set())

    def test_instrumental_titles(self):
        for title in ("Song (Instrumental)", "Song [Inst.]", "Song - Instrumental Version", "Song (Instrumental ver.)",
                      "Song (feat. X) [Instrumental]", "Song (Original Instrumental Mix)", "Песня (инструментал)",
                      "曲 (インスト)"):
            self.assertTrue(L.is_instrumental_title(title), title)
        # Karaoke lyrics are sung along to; the rest only contain the word.
        for title in ("Song (Karaoke Version)", "Song (Off Vocal)", "Song (Live at the Smithsonian Inst.)",
                      "Instrumental", "Instrumental Love", "Song", None):
            self.assertFalse(L.is_instrumental_title(title), title)

    def test_search_title_keeps_meaningful_versions(self):
        self.assertEqual(L.search_title("Song (feat. X) [Official Video]"), "Song")
        self.assertEqual(L.search_title("Song - Remastered 2009"), "Song")
        self.assertEqual(L.search_title("Song (Live)"), "Song (Live)")

    def test_natural_order_only_for_person_names(self):
        self.assertEqual(L.natural_order_name("Cash, Johnny"), "Johnny Cash")
        self.assertIsNone(L.natural_order_name("Earth, Wind & Fire"))
        self.assertIsNone(L.natural_order_name("Tyler, The Creator"))

    def test_query_variants(self):
        q = L.make_query(["Unknown Artist", None], ["Muse - Uprising"], "", 305)
        self.assertEqual(q.pairs[0], ("Muse", "Uprising"))
        q = L.make_query(["Cash, Johnny"], ["Hurt (Official Video)"], "", 218)
        self.assertEqual(q.pairs[0], ("Johnny Cash", "Hurt"))
        self.assertEqual(L.make_query(["Various Artists"], ["Song"]).pairs, [])
        self.assertEqual(L.make_query(["Artist"], [None, ""]).pairs, [])


class LyricsText(unittest.TestCase):
    def test_normalize_synced(self):
        raw = "[ar:Someone]\r\n[00:00.00] 作词 : Somebody\n[00:01] Hello\n[00:02.5]World\n[00:03:20][00:09.10]Twice"
        self.assertEqual(L.normalize_synced(raw),
                         "[ar:Someone]\n[00:01.00] Hello\n[00:02.50]World\n[00:03.20][00:09.10]Twice")
        self.assertTrue(L.is_synced(L.normalize_synced("[00:01]a\n[00:02]b")))

    def test_check_synced(self):
        self.assertIsNone(L.check_synced(SYNCED, 215))
        self.assertIn("past the end", L.check_synced(SYNCED, 180))
        self.assertIn("fake", L.check_synced("[00:00.00]a\n[00:00.00]b\n[00:00.00]c", 200))
        self.assertIn("few", L.check_synced("[00:01.00]a\n[00:02.00]", 200))

    def test_check_plain(self):
        self.assertEqual(L.check_plain("Instrumental"), "instrumental")
        self.assertEqual(L.check_plain("纯音乐，请欣赏"), "instrumental")
        self.assertIsNone(L.check_plain("Verse one here\n[Instrumental break]\nVerse two here"))
        self.assertEqual(L.check_plain("Lyrics for this song have yet to be released. Please check back"),
                         "placeholder text")

    def test_synced_to_plain(self):
        self.assertEqual(L.synced_to_plain("[ar:X]\n[00:01.00]a\n[00:02.00]\n[00:03.00]b"), "a\n\nb")


GENIUS_PAGE = """<html><body><div class="Header">Nav</div>
<div data-lyrics-container="true" class="Lyrics__Container-sc-1"><div class="LyricsHeader__Container-sc-2">12 Contributors<span>Song Lyrics</span></div>[Verse 1]<br/>Line <a href="#"><span>one</span></a> &amp; more<br/>Line two<div data-exclude-from-selection="true"><span>You might also like</span></div></div>
<div class="RightSidebar">ad</div>
<div data-lyrics-container="true" class="Lyrics__Container-sc-1">[Chorus]<br>Line three<br/><i>Line four</i></div>
<div class="Footer">footer</div></body></html>"""


class GeniusParsing(unittest.TestCase):
    def test_lyrics_containers(self):
        self.assertEqual(L.parse_genius_html(GENIUS_PAGE),
                         "[Verse 1]\nLine one & more\nLine two\n[Chorus]\nLine three\nLine four")

    def test_preloaded_state_fallback(self):
        state = {"songPage": {"lyricsData": {"body": {"html": "<p>Ligne un<br>L'autre été</p>"}}}}
        literal = json.dumps(state).replace("\\", "\\\\").replace("'", "\\'")
        page = "<script>window.__PRELOADED_STATE__ = JSON.parse('%s');</script>" % literal
        self.assertEqual(L.parse_genius_html(page), "Ligne un\nL'autre été")


class Engine(WebTestCase):
    def test_exact_lrclib_get_costs_one_request(self):
        web = self.use({L.LRCLIB_GET: lrc_item(1, "Queen", "Bohemian Rhapsody", 215.0, album="A Night at the Opera")})
        c = L.find_lyrics(["Queen"], ["Bohemian Rhapsody"], "A Night at the Opera", 214.6)
        self.assertEqual((c.source, c.kind), ("lrclib", "synced"))
        self.assertEqual(len(web.calls), 1)

    def test_cyrillic_track_is_found(self):
        synced = "[00:12.30]Тёплое место\n[00:15.00]Но улицы ждут\n[00:19.80]Отпечатков наших ног"
        self.use({L.LRCLIB_SEARCH: [lrc_item(7, "Зима", "Ночная смена", 285.0, synced=synced, plain=None)]})
        c = L.find_lyrics(["Зима"], ["Ночная смена"], "", 284.0)
        self.assertEqual((c.source, c.kind), ("lrclib", "synced"))

    def test_wrong_artist_and_prefix_titles_are_rejected(self):
        web = self.use({L.LRCLIB_SEARCH: [lrc_item(1, "The Rolling Stones", "Angie", 215.0),
                                          lrc_item(2, "The Beatles", "Angie Baby", 215.0)]})
        self.assertIsNone(L.find_lyrics(["The Beatles"], ["Angie"], "", 215.0))
        self.assertEqual(web.count(L.GENIUS_SEARCH), 1)

    def test_longer_version_is_demoted_and_synced_found_elsewhere(self):
        self.use({
            L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 245.0)],
            L.NETEASE_SEARCH: {"result": {"songs": [
                {"id": 11, "name": "Song", "artists": [{"name": "Artist"}], "album": {"name": "LP"}, "duration": 216000},
                {"id": 12, "name": "Song", "artists": [{"name": "Another"}], "album": {"name": "LP"}, "duration": 215000}]}},
            L.NETEASE_LYRIC: lambda p: {"lrc": {"lyric": SYNCED}} if p["id"] == 11 else None,
        })
        c = L.find_lyrics(["Artist"], ["Song"], "", 215.0)
        self.assertEqual((c.source, c.kind, c.ref), ("netease", "synced", 11))

    def test_plain_fallback_when_no_source_has_synced(self):
        web = self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 245.0)]})
        c = L.find_lyrics(["Artist"], ["Song"], "", 215.0)
        self.assertEqual((c.source, c.kind), ("lrclib", "plain"))
        self.assertEqual(c.text, PLAIN)
        self.assertEqual(web.count(L.GENIUS_SEARCH), 0)

    def test_extended_mix_gives_plain_lyrics_for_radio_edit(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 450.0)]})
        c = L.find_lyrics(["Artist"], ["Song"], "", 210.0)
        self.assertEqual((c.kind, c.text), ("plain", PLAIN))

    def test_reprise_is_not_the_song(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song (Reprise)", 70.0, synced=None)]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 210.0))

    def test_synced_running_past_the_track_end_is_not_written_as_synced(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 200.0, plain=None)]})
        c = L.find_lyrics(["Artist"], ["Song"], "", 200.0)
        self.assertEqual(c.kind, "plain")
        self.assertEqual(c.text, PLAIN)

    def test_synced_only_never_returns_plain_nor_asks_genius(self):
        web = self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 215.0, synced=None)]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0, synced_only=True))
        self.assertEqual(web.count(L.GENIUS_SEARCH), 0)

    def test_instrumental_needs_every_source_to_agree(self):
        web = self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 215.0, None, None, instrumental=True)]})
        c = L.find_lyrics(["Artist"], ["Song"], "", 216.0, synced_only=True)
        self.assertEqual(c.kind, "instrumental")
        self.assertGreater(web.count(L.NETEASE_SEARCH), 0)
        self.assertGreater(web.count(L.GENIUS_SEARCH), 0)

    def test_instrumental_flag_and_lyrics_elsewhere_give_neither(self):
        flagged = [lrc_item(1, "Artist", "Song", 215.0, None, None, instrumental=True)]
        log = []
        self.use({L.LRCLIB_SEARCH: flagged,
                  L.NETEASE_SEARCH: {"result": {"songs": [{"id": 11, "name": "Song", "artists": [{"name": "Artist"}],
                                                           "album": {"name": "LP"}, "duration": 215000}]}},
                  L.NETEASE_LYRIC: {"lrc": {"lyric": SYNCED}}})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0, log=log.append))
        self.assertIn("[lyrics] lrclib marks it instrumental but netease has lyrics: using neither", log)
        search = {"response": {"sections": [{"type": "song", "hits": [
            {"type": "song", "result": {"id": 2, "title": "Song", "primary_artist": {"name": "Artist"},
                                        "url": "https://genius.com/Artist-song-lyrics", "lyrics_state": "complete"}}]}]}}
        self.use({L.LRCLIB_SEARCH: flagged, L.GENIUS_SEARCH: search, "https://genius.com/Artist-song-lyrics": GENIUS_PAGE})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0, synced_only=True))

    def test_instrumental_flag_needs_the_exact_track(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Songs", 215.0, None, None, instrumental=True)]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0))
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 215.0, None, None, instrumental=True,
                                             album="Song (Instrumental Version)")]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0))
        self.assertEqual(L.find_lyrics(["Artist"], ["Song"], "Song (Instrumental Version)", 215.0).kind, "instrumental")

    def test_instrumental_flag_of_another_recording_is_ignored(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 300.0, None, None, instrumental=True)]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 216.0))

    def test_karaoke_version_is_rejected(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song (Karaoke Version)", 215.0)]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "", 215.0))

    def test_generic_titles_need_the_album(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Intro", 60.0, album="Other Album")]})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Intro"], "My Album", 60.0))

    def test_genius_skips_translation_pages(self):
        def search(_p):
            return {"response": {"sections": [{"type": "song", "hits": [
                {"type": "song", "result": {"id": 1, "title": "Ночная смена (English Translation)",
                                            "primary_artist": {"name": "Genius English Translations"},
                                            "url": "https://genius.com/translation", "lyrics_state": "complete"}},
                {"type": "song", "result": {"id": 2, "title": "Ночная смена (Nochnaya smena)",
                                            "primary_artist": {"name": "Зима (Zima)"}, "artist_names": "Зима (Zima)",
                                            "url": "https://genius.com/Zima-nochnaya-smena-lyrics",
                                            "lyrics_state": "complete"}}]}]}}
        page = GENIUS_PAGE.replace("Line one", "Тёплое место").replace("Line two", "Но улицы ждут")
        page = page.replace("Line three", "Отпечатков наших ног").replace("Line four", "Звёздная пыль")
        self.use({L.GENIUS_SEARCH: search, "https://genius.com/Zima-nochnaya-smena-lyrics": page,
                  "https://genius.com/translation": "<div data-lyrics-container=\"true\">Warm place<br>x</div>"})
        c = L.find_lyrics(["Зима"], ["Ночная смена"], "", 285.0)
        self.assertEqual((c.source, c.kind, c.url), ("genius", "plain", "https://genius.com/Zima-nochnaya-smena-lyrics"))
        self.assertIn("Но улицы ждут", c.text)

    def test_lyrics_in_wrong_script_are_rejected(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Зима", "Ночная смена", 285.0, synced=None,
                                             plain="Warm place, but the streets are waiting\nfor our footprints")]})
        self.assertIsNone(L.find_lyrics(["Зима"], ["Ночная смена"], "", 285.0))

    def test_network_down(self):
        self.use({})
        self.assertIsNone(L.find_lyrics(["Artist"], ["Song"], "Album", 215.0))

    def test_search_all_reports_rejections(self):
        self.use({L.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 215.0), lrc_item(2, "Other", "Song", 215.0)]})
        cands = L.search_all(["Artist"], ["Song"], "", 215.0)
        self.assertTrue(cands[0].ok)
        bad = [c for c in cands if c.artist == "Other"][0]
        self.assertFalse(bad.ok)
        self.assertTrue(any("artist" in r for r in bad.reasons))
        self.assertEqual(set(cands[0].to_dict()), {"source", "artist", "title", "album", "duration", "delta",
                                                   "kind", "ok", "score", "reasons", "url", "text"})


if __name__ == "__main__":
    unittest.main()
