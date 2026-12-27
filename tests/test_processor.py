import unittest

from pyscrob.models import EditRule, Track
from pyscrob.processor import CleaningRules, TrackProcessor, clean_track


class TestFirstArtistOnly(unittest.TestCase):
    def test_multi_artist_list_keeps_first_and_preserves_comma_names(self) -> None:
        rules = CleaningRules(first_artist_only=True)

        collab = Track(
            artist="Tyler, The Creator, Kali Uchis",
            title="See You Again",
            album="Flower Boy",
            album_artist="Tyler, The Creator, Kali Uchis",
            artists=("Tyler, The Creator", "Kali Uchis"),
            album_artists=("Tyler, The Creator", "Kali Uchis"),
        )
        cleaned = clean_track(collab, rules)
        self.assertEqual(cleaned.artist, "Tyler, The Creator")
        self.assertEqual(cleaned.artists, ("Tyler, The Creator",))
        self.assertEqual(cleaned.album_artist, "Tyler, The Creator")
        self.assertEqual(cleaned.album_artists, ("Tyler, The Creator",))

        # Single artists containing commas must never be split
        for band in ("Tyler, The Creator", "Black Country, New Road"):
            with self.subTest(band=band):
                single = Track(
                    artist=band,
                    title="Track",
                    album_artist=band,
                    artists=(band,),
                    album_artists=(band,),
                )
                result = clean_track(single, rules)
                self.assertEqual(result.artist, band)
                self.assertEqual(result.artists, (band,))
                self.assertEqual(result.album_artist, band)

        # Unstructured tracks without OS-level artists tuple are never split on commas
        unstructured = Track(artist="Black Country, New Road", title="Chaos Space Marine")
        self.assertEqual(clean_track(unstructured, rules), unstructured)

    def test_album_artist_edge_cases(self) -> None:
        rules = CleaningRules(first_artist_only=True)

        mirrored = Track(
            artist="Artist A, Artist B",
            title="Song",
            album_artist="Artist A, Artist B",
            artists=("Artist A", "Artist B"),
            album_artists=("Artist A, Artist B",),
        )
        cleaned_mirrored = clean_track(mirrored, rules)
        self.assertEqual(cleaned_mirrored.artist, "Artist A")
        self.assertEqual(cleaned_mirrored.album_artist, "Artist A")
        self.assertEqual(cleaned_mirrored.album_artists, ("Artist A",))

        compilation = Track(
            artist="Artist A, Artist B",
            title="Song",
            album_artist="Various Artists",
            artists=("Artist A", "Artist B"),
            album_artists=("Various Artists",),
        )
        cleaned_comp = clean_track(compilation, rules)
        self.assertEqual(cleaned_comp.artist, "Artist A")
        self.assertEqual(cleaned_comp.album_artist, "Various Artists")
        self.assertEqual(cleaned_comp.album_artists, ("Various Artists",))

        empty_aa = Track(
            artist="Artist A, Artist B",
            title="Song",
            album_artist="",
            artists=("Artist A", "Artist B"),
            album_artists=(),
        )
        cleaned_empty = clean_track(empty_aa, rules)
        self.assertEqual(cleaned_empty.artist, "Artist A")
        self.assertEqual(cleaned_empty.album_artist, "")
        self.assertEqual(cleaned_empty.album_artists, ())

    def test_disabled_keeps_full_artist_string(self) -> None:
        track = Track(
            artist="Tyler, The Creator, Kali Uchis",
            title="See You Again",
            artists=("Tyler, The Creator", "Kali Uchis"),
        )
        self.assertEqual(clean_track(track, CleaningRules(first_artist_only=False)), track)


class TestYouTubeCleaning(unittest.TestCase):
    def test_browser_video_splits_artist_and_strips_noise(self) -> None:
        t1 = Track(
            artist="DeftonesVEVO",
            title="Deftones - Digital Bath (Official Music Video)",
            album="",
            album_artist="DeftonesVEVO",
            artists=("DeftonesVEVO",),
            album_artists=("DeftonesVEVO",),
        )
        c1 = clean_track(t1, player_name="firefox")
        self.assertEqual(c1.artist, "Deftones")
        self.assertEqual(c1.artists, ("Deftones",))
        self.assertEqual(c1.title, "Digital Bath")
        self.assertEqual(c1.album_artist, "Deftones")
        self.assertEqual(c1.album_artists, ("Deftones",))

        t2 = Track(
            artist="SomeUploader",
            title="Tyler, The Creator - EARFQUAKE [Official Audio] [4K]",
            album="",
            artists=("SomeUploader",),
        )
        c2 = clean_track(t2, player_name="chromium")
        self.assertEqual(c2.artist, "Tyler, The Creator")
        self.assertEqual(c2.title, "EARFQUAKE")

        t3 = Track(
            artist="Radiohead",
            title='Radiohead - "Creep" (Official Video)',
            album="",
            artists=("Radiohead",),
        )
        c3 = clean_track(t3, player_name="firefox")
        self.assertEqual(c3.artist, "Radiohead")
        self.assertEqual(c3.title, "Creep")

    def test_topic_channel_strips_suffix_and_never_splits_title(self) -> None:
        track = Track(
            artist="SEGA SOUND TEAM - Topic",
            title='Open Your Heart - Main Theme of "Sonic Adventure"',
            album="",
            album_artist="SEGA SOUND TEAM - Topic",
            artists=("SEGA SOUND TEAM - Topic",),
            album_artists=("SEGA SOUND TEAM - Topic",),
            url="https://www.youtube.com/watch?v=123",
        )
        cleaned = clean_track(track, player_name="firefox")
        self.assertEqual(cleaned.artist, "SEGA SOUND TEAM")
        self.assertEqual(cleaned.album_artist, "SEGA SOUND TEAM")
        self.assertEqual(cleaned.title, 'Open Your Heart - Main Theme of "Sonic Adventure"')

    def test_youtube_music_with_album_and_non_youtube_players_do_not_split(self) -> None:
        ytm = Track(
            artist="Crush 40",
            title='Open Your Heart - Main Theme of "Sonic Adventure"',
            album="SA OST",
            artists=("Crush 40",),
            url="https://music.youtube.com/watch?v=abc",
        )
        self.assertEqual(clean_track(ytm, player_name="firefox"), ytm)

        mpv_yt = Track(
            artist="Channel",
            title="Deftones - Minerva",
            album="",
            url="https://www.youtube.com/watch?v=xyz",
        )
        cleaned_mpv_yt = clean_track(mpv_yt, player_name="mpv")
        self.assertEqual(cleaned_mpv_yt.artist, "Deftones")
        self.assertEqual(cleaned_mpv_yt.title, "Minerva")

        mpv_local = Track(
            artist="Deftones",
            title="Change - Acoustic",
            album="",
            url="",
        )
        self.assertEqual(clean_track(mpv_local, player_name="mpv"), mpv_local)

        for player in ("spotify", "soloist"):
            with self.subTest(player=player):
                other = Track(artist="Crush 40", title="Open Your Heart - Main Theme", album="")
                self.assertEqual(clean_track(other, player_name=player), other)

    def test_guards_real_titles_and_disabled_flags(self) -> None:
        video_games = Track(
            artist="Lana Del Rey",
            title="Lana Del Rey - Video Games",
            album="",
            url="https://www.youtube.com/watch?v=abc",
        )
        cleaned_vg = clean_track(video_games, player_name="firefox")
        self.assertEqual(cleaned_vg.artist, "Lana Del Rey")
        self.assertEqual(cleaned_vg.title, "Video Games")

        remaster_kept = Track(
            artist="Deftones",
            title="Change - Remastered",
            album="",
            url="https://www.youtube.com/watch?v=def",
        )
        no_remaster = CleaningRules(strip_remastered=False)
        cleaned_kept = clean_track(remaster_kept, no_remaster, player_name="firefox")
        self.assertEqual(cleaned_kept.artist, "Deftones")
        self.assertEqual(cleaned_kept.title, "Change - Remastered")

        yt_disabled = Track(
            artist="SEGA SOUND TEAM - Topic",
            title="Artist - Song (Official Music Video)",
            album="",
            url="https://www.youtube.com/watch?v=ghi",
        )
        self.assertEqual(
            clean_track(yt_disabled, CleaningRules(parse_youtube=False), player_name="firefox"),
            yt_disabled,
        )


class TestStandardTagCleaning(unittest.TestCase):
    def test_strip_remastered_variants_and_toggle(self) -> None:
        cases = (
            "Song - Remastered",
            "Song - 2011 Remaster",
            "Song (Remastered 2009)",
            "Song [2020 Remastered Version]",
            "Song (2009 Digital Remaster)",
            "Song (Stereo Remaster)",
            "Song (24-Bit Remaster)",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                cleaned = clean_track(Track(artist="A", title=raw, album=raw))
                self.assertEqual(cleaned.title, "Song")
                self.assertEqual(cleaned.album, "Song")

        kept = clean_track(
            Track(artist="A", title="Song - 2011 Remaster"),
            CleaningRules(strip_remastered=False),
        )
        self.assertEqual(kept.title, "Song - 2011 Remaster")

    def test_strip_release_type_and_preserve_single_version_or_edit(self) -> None:
        for raw in ("Track - Single", "Track - EP", "Track (Single)", "Track [EP]", "Track (E.P.)"):
            with self.subTest(raw=raw):
                cleaned = clean_track(Track(artist="A", title=raw, album=raw))
                self.assertEqual(cleaned.title, "Track")
                self.assertEqual(cleaned.album, "Track")

        for preserved in ("Track (Single Version)", "Track - Single Edit"):
            with self.subTest(preserved=preserved):
                cleaned = clean_track(Track(artist="A", title=preserved, album=preserved))
                self.assertEqual(cleaned.title, preserved)
                self.assertEqual(cleaned.album, preserved)

    def test_strip_edition_and_preserve_non_edition_parentheticals(self) -> None:
        for raw in (
            "Album (Deluxe)",
            "Album (Deluxe Edition)",
            "Album (Super Deluxe)",
            "Album (20th Anniversary Edition)",
            "Album (20th Anniversary Deluxe Edition)",
            "Album (Bonus Track Version)",
            "Album (Special Edition)",
            "Album (2015 Reissue)",
        ):
            with self.subTest(raw=raw):
                cleaned = clean_track(Track(artist="A", title=raw, album=raw))
                self.assertEqual(cleaned.title, "Album")
                self.assertEqual(cleaned.album, "Album")

        for preserved in (
            "Song (Acoustic Version)",
            "Song (Live)",
            "Song (Radio Edit)",
            "Album (Original Soundtrack)",
            "Album (Gold)",
            "Album (Digital)",
            "Album (Special)",
        ):
            with self.subTest(preserved=preserved):
                cleaned = clean_track(Track(artist="A", title=preserved, album=preserved))
                self.assertEqual(cleaned.title, preserved)
                self.assertEqual(cleaned.album, preserved)

    def test_strip_explicit_and_stacked_tags_and_nonempty_guard(self) -> None:
        for raw in (
            "Song [Explicit]",
            "Song (Explicit)",
            "Song - Explicit",
            "Song [Clean]",
            "Song (Clean Version)",
            "Song - 2011 Remaster [Explicit]",
            "Song (Deluxe Edition) [Explicit]",
        ):
            with self.subTest(raw=raw):
                cleaned = clean_track(Track(artist="A", title=raw, album=raw))
                self.assertEqual(cleaned.title, "Song")
                self.assertEqual(cleaned.album, "Song")

        yt_stacked = Track(
            artist="Uploader",
            title="Artist - Song - 2011 Remaster (Official Music Video) [Explicit]",
            album="",
            url="https://www.youtube.com/watch?v=stack",
        )
        cleaned_stack = clean_track(yt_stacked, player_name="firefox")
        self.assertEqual(cleaned_stack.artist, "Artist")
        self.assertEqual(cleaned_stack.title, "Song")

        # Non-empty guard: literal words matching tags must never become empty strings
        for literal in ("Explicit", "Remastered", "Single"):
            with self.subTest(literal=literal):
                track = Track(artist="A", title=literal, album=literal)
                self.assertEqual(clean_track(track), track)


class TestTrackProcessorPrecedence(unittest.TestCase):
    def test_cleaning_runs_before_saved_edit_lookup_keyed_on_raw_track(self) -> None:
        raw = Track(
            artist="Tyler, The Creator, Kali Uchis",
            title="See You Again - 2011 Remaster [Explicit]",
            album="Flower Boy (Deluxe Edition)",
            artists=("Tyler, The Creator", "Kali Uchis"),
        )
        seen_keys: list[tuple[str, str]] = []

        def fake_lookup(artist: str, title: str) -> EditRule | None:
            seen_keys.append((artist, title))
            if (artist, title) == (raw.artist, raw.title):
                return EditRule(artist=None, title="See You Again (Override)", album=None, album_artist=None)
            return None

        processor = TrackProcessor(
            cleaning=CleaningRules(first_artist_only=True),
            edit_lookup=fake_lookup,
        )
        processed = processor.process(raw, player_name="spotify")

        self.assertEqual(seen_keys, [(raw.artist, raw.title)])
        self.assertIsNotNone(processed)
        assert processed is not None
        # Saved edit overrode title, while cleaning preserved artist & album fixes
        self.assertEqual(processed.artist, "Tyler, The Creator")
        self.assertEqual(processed.title, "See You Again (Override)")
        self.assertEqual(processed.album, "Flower Boy")


if __name__ == "__main__":
    unittest.main()
