from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import csv
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import audio_audit_metadata as audio_metadata
import find_local_tracks_on_spotify as local_audit
import find_missed_soundcloud_releases as audit


def track(**changes):
    return {
        "id": "1234567890", "url": "https://soundcloud.com/tape-b-official/flip",
        "title": "Original Artist - Song (Tape B Flip)", "uploader": "Tape B", "credits": "Tape B",
        "duration_ms": 150_000, "isrc": "", "date": "2026-10-01", **changes,
    }


def spotify_track(title, artist="Tape B", *, duration=150_000, isrc=""):
    return {"id": "test", "name": title, "artists": [{"name": artist}], "duration_ms": duration,
            "external_ids": {"isrc": isrc}, "is_playable": True}


class ReleaseAuditTests(unittest.TestCase):
    def test_portable_roots_and_missed_audit_without_download_history(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            music = directory / "My Music"
            music.mkdir()
            artists = directory / "artists.txt"
            artists.write_text("# Favorites\nTape B\n", encoding="utf-8")
            reports = directory / "reports"
            upload = track()
            coverage = [{"artist": "Tape B", "profiles": "https://soundcloud.com/tape-b-official"}]
            with patch.object(audit, "capture", return_value=({upload["id"]: (upload, {"Tape B": "Profile upload"})}, coverage)):
                self.assertEqual(audit.main(["--artist-file", str(artists), "--music-dir", str(music),
                                             "--no-history", "--skip-spotify", "--report-dir", str(reports)]), 0)
            self.assertEqual(audit.library_roots(music, None), [music])
            self.assertEqual(audit.library_roots(None, None), [Path("downloads").resolve()])
            report, = reports.glob("*/review.csv")
            with report.open(encoding="utf-8-sig", newline="") as file:
                self.assertEqual([row["status"] for row in csv.DictReader(file)], ["spotify_unchecked"])

    def test_dismissed_track_ids_survive_title_changes_and_hide_both_reports(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            prefs = directory / "soundcloud-dismissals.txt"
            prefs.write_text("# studio sessions\n1234567890\nsoundcloud:tracks:2 # another take\n", encoding="utf-8")
            dismissed = audit.read_dismissed_tracks(prefs)
            upload = track(title="Renamed upload")
            tracks = {upload["id"]: (upload, {"Tape B": "Profile upload"})}
            rows = audit.build_rows(tracks, [], (({}, {}, {}), True), (set(), set(), []), 1200, dismissed)
            self.assertEqual(rows[0]["status"], "dismissed")
            rows.extend([track(id="2", status="spotify_possible", dismissed=True),
                         track(id="3", status="spotify_no_match", dismissed=False)])
            summary = {}
            audit.write_reports(directory, rows, [], summary)
            for report, expected in (("all_tracks.csv", ["1234567890", "2", "3"]),
                                     ("candidates.csv", ["3"]), ("review.csv", [])):
                with (directory / report).open(encoding="utf-8-sig", newline="") as file:
                    self.assertEqual([row["id"] for row in csv.DictReader(file)], expected)
            self.assertEqual(summary["dismissed_tracks"], 2)
            self.assertEqual(summary["candidate_count"], 1)

    def test_report_directories_include_offset_and_avoid_collisions(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            now = datetime(2026, 11, 25, 2, 4, 9, tzinfo=timezone.utc)
            first = audit.create_report_directory(base, "local-spotify", now=now)
            second = audit.create_report_directory(base, "local-spotify", now=now)
            self.assertEqual(first.name, "2026-11-25_02-04-09_+0000-local-spotify")
            self.assertEqual(second.name, first.name + "-02")
            summer = audit.create_report_directory(base, "missed-soundcloud", now=datetime(2026, 7, 1, 2, 4, 9, tzinfo=timezone.utc))
            self.assertEqual(summer.name, "2026-07-01_02-04-09_+0000-missed-soundcloud")

    def test_spotify_version_titles_and_artist_credits(self):
        artists = {audit.artist_key("Tape B")}
        item = track()
        original = spotify_track("Song")
        same_version = spotify_track("Song - Tape B Flip", "Original Artist")
        other_edit = spotify_track("Song - Other Artist Flip")
        self.assertIsNone(audit.spotify_result(item, artists, [original, other_edit]))
        self.assertEqual(audit.spotify_result(item, artists, [same_version])["status"], "spotify_listed")

    def test_shared_isrc_or_shared_mix_suffix_does_not_hide_a_different_song(self):
        artists = {audit.artist_key("Tape B")}
        soundcloud = track(title="First Song - Original Mix", isrc="QZTGW2606230")
        spotify = spotify_track("Second Song - Original Mix", isrc=soundcloud["isrc"])
        self.assertEqual(audit.spotify_result(soundcloud, artists, [spotify])["status"], "spotify_possible")
        spotify["external_ids"] = {}
        self.assertIsNone(audit.spotify_result(soundcloud, artists, [spotify]))

    def test_remix_search_credit_requires_the_remixer(self):
        item = track(credits="Original Artist")
        self.assertEqual(audit.credit_evidence(item, audit.artist_key("Tape B")), "Version credit in title")
        self.assertEqual(audit.credit_evidence(item, audit.artist_key("Original Artist")), "")

    def test_feature_credits_can_move_to_artist_field_without_losing_version(self):
        artists = {audit.artist_key("Able Grey")}
        item = track(title="How Ya Feelin' Now (w/ Yilun)", uploader="Able Grey", credits="Able Grey, Yilun")
        match = spotify_track("How Ya Feelin' Now", "Able Grey")
        self.assertEqual(audit.spotify_result(item, artists, [match])["status"], "spotify_listed")
        edit = track(title="How Ya Feelin' Now (w/ Yilun) (VIP)", uploader="Able Grey")
        self.assertIsNone(audit.spotify_result(edit, artists, [match]))

    def test_history_namespaces_are_independent_and_history_does_not_prove_a_file(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "downloaded_songs.txt").write_text("youtube 1234567890\nsoundcloud 4444444444\n", encoding="utf-8")
            (folder / "download_log.txt").write_text(audit.legacy_id(track()) + "\n", encoding="utf-8")
            history = audit.load_history(folder)
        index = (defaultdict(list), defaultdict(list), defaultdict(list))
        uploads = {"1234567890": (track(), {"Tape B": "Profile upload"})}
        row, = audit.build_rows(uploads, [], (index, True), history, 1200)
        self.assertFalse(row["id_history"])
        self.assertTrue(row["title_history"])
        self.assertEqual(row["status"], "history_only")
        self.assertEqual(history[0], {"4444444444"})

    def test_moved_file_is_found_via_source_tag_through_nested_folders(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / "Various" / "Album" / "Disc 2" / "Retitled.mp3.mp3"
            audio.parent.mkdir(parents=True)
            audio.write_bytes(b"fixture")
            item = track()
            metadata = SimpleNamespace(tags={"TPE1": ["Tape B"], "TXXX:purl": [item["url"] + "?utm_source=test"]},
                                       info=SimpleNamespace(length=150))
            with closing(sqlite3.connect(":memory:")) as db, patch.object(audio_metadata, "MP3", return_value=metadata) as reader:
                local_audit.scan_library([root], db)
                index, seeds, counts, errors, _, hits = audit.scan_audio([root], {"tapeb"}, db)
                self.assertEqual((hits, reader.call_count), (1, 1))
            self.assertEqual(counts[str(root)], 1)
            self.assertEqual(errors, [])
            self.assertEqual(audit.local_matches(item, {"tapeb"}, index, False), {audio: "SoundCloud URL tag"})
            self.assertEqual(seeds["tapeb"]["https://soundcloud.com/tape-b-official"].count, 1)

    def test_saved_track_id_recovers_a_renamed_soundcloud_profile(self):
        catalog = Mock()
        catalog.profile.side_effect = audit.LookupError("gone", 404)
        profile = {"name": "Ascension", "url": "https://soundcloud.com/itsascensionmusic", "id": "123", "verified": False}
        catalog.profile_for_track.return_value = profile
        seeds = {"https://soundcloud.com/old-handle": audit.ProfileSeed(2, {"1234567890"})}
        profiles, _, _, errors = audit.find_profiles(catalog, "ascension", "Ascension", seeds, [])
        self.assertEqual(profiles, [profile])
        self.assertEqual(errors, [])
        catalog.profile_for_track.assert_called_once_with("1234567890")

    def test_uploads_follow_next_page_and_reuse_only_completed_captures(self):
        with closing(sqlite3.connect(":memory:")) as db:
            catalog = audit.SoundCloudCatalog(None, audit.Lookups(db))
            url = "https://api-v2.soundcloud.com/users/123/tracks?offset=2"
            first = {"id": 1, "title": "First", "permalink_url": "https://soundcloud.com/test/first"}
            second = {"id": 2, "title": "Second", "permalink_url": "https://soundcloud.com/test/second"}
            catalog.fetch = Mock(side_effect=[{"collection": [first], "next_href": url}, audit.LookupError("failed")])
            profile = {"id": "123", "tracks": 2}
            rows, note = catalog.uploads(profile)
            self.assertEqual((len(rows), note), (1, "failed"))
            catalog.fetch = Mock(side_effect=[{"collection": [first], "next_href": url}, {"collection": [second]}])
            rows, note = catalog.uploads(profile)
            self.assertEqual(([row["id"] for row in rows], note), (["1", "2"], ""))
            catalog.fetch.assert_called_with(url, None, tracks=True)
            self.assertEqual(catalog.uploads(profile), (rows, ""))
            self.assertEqual(catalog.fetch.call_count, 2)

    def test_reports_keep_pending_spotify_rows_out_of_candidates(self):
        rows = [track(status="spotify_unchecked"), track(title="No listing", status="spotify_no_match"),
                track(title="Found", status="spotify_listed")]
        with TemporaryDirectory() as temp:
            path = Path(temp)
            audit.write_reports(path, rows, [], {})
            with (path / "candidates.csv").open(encoding="utf-8-sig", newline="") as file:
                self.assertEqual([row["title"] for row in csv.DictReader(file)], ["No listing"])
            with (path / "review.csv").open(encoding="utf-8-sig", newline="") as file:
                self.assertEqual([row["status"] for row in csv.DictReader(file)], ["spotify_unchecked"])
            with (path / "on_spotify.csv").open(encoding="utf-8-sig", newline="") as file:
                self.assertEqual([row["status"] for row in csv.DictReader(file)], ["spotify_listed"])

    def test_history_report_includes_either_history_flag_and_excludes_local_matches(self):
        tracks = [track(id=str(number), title=title, url=f"https://soundcloud.com/tape-b-official/{number}")
                  for number, title in enumerate(("Both", "ID only", "Title only", "Still local", "New"), 1)]
        ids = {"1", "2", "4"}
        titles = {audit.legacy_id(tracks[index]) for index in (0, 2, 3)}
        still_local = tracks[3]["url"]
        index = ({still_local: [audit.Audio(Path("still-local.mp3"), set(), set(), still_local, 150000)]}, {}, {})
        uploads = {item["id"]: (item, {"Tape B": "Profile upload"}) for item in tracks}
        rows = audit.build_rows(uploads, [], (index, True), (ids, titles, []), 1200)
        with TemporaryDirectory() as temp:
            path = Path(temp)
            audit.write_reports(path, rows, [], {})
            with (path / "history_missing_local.csv").open(encoding="utf-8-sig", newline="") as file:
                missing = {row["id"]: row for row in csv.DictReader(file)}
            self.assertEqual({key: (row["id_history"], row["title_history"]) for key, row in missing.items()},
                             {"1": ("True", "True"), "2": ("True", "False"), "3": ("False", "True")})
            self.assertTrue(all(not row["local_evidence"] and row["spotify_evidence"] for row in missing.values()))

    def test_preview_and_duration_filters_keep_uploads_out_of_spotify_and_review(self):
        tracks = [track(id=str(number), title=title, duration_ms=duration)
                  for number, (title, duration) in enumerate((
                      ("Hadouken", 30_000), ("Short intro", 12_000), ("Song [Preview]", 65_000),
                      ("Long mix", 1_200_001), ("Full title", 30_001), ("Unknown duration", 0),
                  ), 1)]
        uploads = {item["id"]: (item, {"Tape B": "Profile upload"}) for item in tracks}
        rows = audit.build_rows(uploads, [], (({}, {}, {}), True), ({"1"}, set(), []), 1200)
        self.assertEqual({row["id"] for row in rows if row["status"] == "spotify_unchecked"}, {"5", "6"})
        with TemporaryDirectory() as temp:
            path = Path(temp)
            audit.write_reports(path, rows, [], {})

            def report(name):
                with (path / name).open(encoding="utf-8-sig", newline="") as file:
                    return {row["id"]: row for row in csv.DictReader(file)}

            excluded = report("previews_and_long_uploads.csv")
            self.assertEqual(set(excluded), {"1", "2", "3", "4"})
            self.assertTrue(all(row["exclusion_reason"] for row in excluded.values()))
            self.assertEqual(excluded["1"]["id_history"], "True")
            self.assertEqual(set(report("review.csv")), {"5", "6"})
            self.assertEqual(report("candidates.csv"), {})
            self.assertEqual(set(report("all_tracks.csv")), set(uploads))


if __name__ == "__main__":
    unittest.main()
