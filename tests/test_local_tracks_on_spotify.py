from contextlib import closing
import csv
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch

import audio_audit_metadata as audio_metadata
import find_local_tracks_on_spotify as audit


def metadata(**changes):
    return {"titles": ["Example - Song"], "artists": ["Example"], "albumartists": [], "isrcs": [],
            "urls": [], "duration_ms": 180000, "error": "", **changes}


def spotify_item(title="Song", artist="Example", duration=180000):
    return {"id": "test", "name": title, "artists": [{"name": artist}], "duration_ms": duration,
            "external_ids": {}, "is_playable": True}


def row(**changes):
    return {"path": "/music/example.mp3", "root": "/music", "title": "Example - Song", "artist": "Example",
            "artist_keys": ["example"], "owner_keys": ["example"], "version_markers": [],
            "isrc": "", "duration_ms": 180000, "status": "spotify_unchecked", **changes}


class LocalSpotifyTests(TestCase):
    def test_previous_cache_is_imported_once_into_shared_report_root(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            legacy = root / ".local-spotify-audit"
            legacy.mkdir()
            base = root / ".artist-release-audit"
            base.mkdir()
            with closing(sqlite3.connect(legacy / "lookups.sqlite3")) as db:
                audit.Lookups(db).put("example", "previous result")
            with patch.object(audit, "ROOT", root):
                with closing(audit.open_cache(base)) as db:
                    cache = audit.Lookups(db)
                    self.assertEqual(cache.get("example", audit.DAY), "previous result")
                    cache.put("example", "newer result")
                with closing(audit.open_cache(base)) as db:
                    self.assertEqual(audit.Lookups(db).get("example", audit.DAY), "newer result")

    def test_nested_paths_and_repeated_roots_preserve_file_occurrences(self):
        with TemporaryDirectory() as temp, closing(sqlite3.connect(":memory:")) as db:
            root = Path(temp)
            for name in ("Example/Album/Disc 2/song.mp3", "Other/song.mp3"):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"fixture")
            with patch.object(audit, "audio_metadata", return_value=metadata()) as reader:
                rows, errors, hits = audit.scan_library([root, root, root / "Example"], db)
                self.assertEqual((len(rows), errors, hits, reader.call_count), (2, [], 0, 2))

    def test_metadata_cache_reuses_unchanged_files_and_rereads_changed_files(self):
        with TemporaryDirectory() as temp, closing(sqlite3.connect(":memory:")) as db:
            root = Path(temp)
            file = root / "song.mp3"
            file.write_bytes(b"fixture")
            with patch.object(audit, "audio_metadata", return_value=metadata()) as reader:
                audit.scan_library([root], db)
                _, _, hits = audit.scan_library([root], db)
                self.assertEqual((hits, reader.call_count), (1, 1))
                file.write_bytes(b"changed fixture")
                audit.scan_library([root], db)
                self.assertEqual(reader.call_count, 2)

    def test_promotional_titles_match_but_remix_and_vip_credits_survive(self):
        local = row(title=audit.clean_title("Example - Song [UKF Premiere]"))
        spotify = Mock()
        spotify.search.return_value = [spotify_item()]
        self.assertEqual(audit.check_record(local, spotify)["status"], "spotify_listed")
        for version in ("(Other Remix)", "(VIP)", "(Example Flip)"):
            local["title"] = "Example - Song " + version
            self.assertEqual(audit.check_record(local, spotify)["status"], "spotify_no_match")
        self.assertIn("Remix Premiere", audit.clean_title("Song (Other Remix Premiere)"))

    def test_named_remixer_can_be_in_spotify_title(self):
        spotify = Mock()
        spotify.search.return_value = [spotify_item("Song - Example Remix", "Original")]
        local = row(title="Original - Song (Example Remix)")
        self.assertEqual(audit.check_record(local, spotify)["status"], "spotify_listed")

    def test_duration_over_ten_seconds_is_different_and_remains_in_review(self):
        spotify = Mock()
        spotify.search.return_value = [spotify_item(duration=170_000)]
        local = row()
        self.assertEqual(audit.check_record(local, spotify)["status"], "spotify_listed")
        spotify.search.return_value = [spotify_item(duration=169_999)]
        result = audit.check_record(local, spotify)
        self.assertEqual(result["status"], "spotify_different_duration")
        self.assertEqual((result["spotify_duration_ms"], result["duration_delta_ms"]), (169_999, 10_001))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audit.write_reports(root, [{**local, **result}], {})
            with (root / "review.csv").open(encoding="utf-8-sig", newline="") as report:
                self.assertEqual([item["status"] for item in csv.DictReader(report)], ["spotify_different_duration"])

    def test_mashup_source_artist_and_ambiguous_remix_name_do_not_count(self):
        root = Path("/music")
        griz = audit.local_record(root / "GRiZ/Lowrider (GRiZ Flip).mp3", root, metadata(
            titles=["Lowrider (Gucci Mane x Migos - I Get The Bag)"], artists=["GRiZ"]))
        lucky = audit.local_record(root / "LUCKY/Flume - Say It (LUCKY REMIX).mp3", root, metadata(
            titles=["Flume - Say It (LUCKY REMIX)"], artists=["LUCKY"]))
        spotify = Mock()
        spotify.search.return_value = [spotify_item("I Get The Bag (feat. Migos)", "Gucci Mane")]
        self.assertEqual(audit.check_record(griz, spotify)["status"], "spotify_no_match")
        spotify.search.return_value = [spotify_item("Say It (Lucky REMIX)", "LuckyBLK")]
        self.assertEqual(audit.check_record(lucky, spotify)["status"], "spotify_no_match")

    def test_isrc_conflict_needs_artist_agreement_and_explains_title_difference(self):
        spotify = Mock()
        candidate = spotify_item("Other Title", "Other Artist")
        candidate["external_ids"] = {"isrc": "QM8DG2579449"}
        spotify.search.return_value = [candidate]
        local = row(isrc="QM8DG2579449")
        result = audit.check_record(local, spotify)
        self.assertEqual(result["status"], "spotify_no_match")
        self.assertIn("same ISRC", result["spotify_evidence"])
        candidate["artists"] = [{"name": "Example"}]
        result = audit.check_record(local, spotify)
        self.assertEqual(result["status"], "spotify_possible")
        self.assertIn("titles differ", result["spotify_evidence"])

    def test_unsearchable_title_is_documented_in_inventory_only(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            local = audit.local_record(root / "Example/❔.mp3", root, metadata(titles=["❔"]))
            audit.write_reports(root, [local], {})
            with (root / "review.csv").open(encoding="utf-8-sig", newline="") as report:
                self.assertEqual(list(csv.DictReader(report)), [])
            with (root / "all_files.csv").open(encoding="utf-8-sig", newline="") as report:
                entry, = csv.DictReader(report)
            self.assertEqual(entry["status"], "spotify_unsearchable")
            self.assertTrue(entry["notes"])
            self.assertNotIn("source_url", entry)

    def test_artist_fallback_is_used_when_the_broad_search_page_is_full(self):
        spotify = Mock()
        spotify.search.side_effect = [[spotify_item("Different") for _ in range(10)], [spotify_item()]]
        self.assertEqual(audit.check_record(row(), spotify)["status"], "spotify_listed")
        self.assertEqual(spotify.search.call_count, 2)
        spotify.search = Mock(return_value=[])
        self.assertEqual(audit.check_record(row(), spotify)["status"], "spotify_no_match")
        self.assertEqual(spotify.search.call_count, 1)

    def test_short_search_page_with_other_artists_can_still_need_artist_filter(self):
        spotify = Mock()
        spotify.search.side_effect = [[spotify_item(artist="Different")], [spotify_item()]]
        self.assertEqual(audit.check_record(row(), spotify)["status"], "spotify_listed")

    def test_full_width_collaboration_credits_match_separate_spotify_artists(self):
        root = Path("/music")
        local = audit.local_record(root / "Collabs/Song.mp3", root, metadata(titles=["Song"], artists=["Example， Guest"]))
        hit = spotify_item()
        hit["artists"].append({"name": "Guest"})
        self.assertEqual(audit.assess_candidate(local, [hit])["status"], "spotify_listed")
        self.assertIsNone(audit.assess_candidate(local, [spotify_item()]))

    def test_duplicate_files_share_checks_even_during_refresh(self):
        with closing(sqlite3.connect(":memory:")) as db:
            spotify = Mock(credentials=("client", "secret"), market="US", age=0, requests_made=1)
            rows = [row(), row(path="/staging/example.mp3")]
            with patch.object(audit, "check_record", return_value={"status": "spotify_listed"}) as check:
                result = audit.check_library(rows, spotify, audit.Lookups(db), limit=1)
            self.assertEqual(check.call_count, 1)
            self.assertEqual(result["reused_file_results"], 1)
            self.assertEqual([item["status"] for item in rows], ["spotify_listed", "spotify_listed"])

    def test_rate_limit_retains_pending_rows_and_cooldown_blocks_next_run(self):
        with closing(sqlite3.connect(":memory:")) as db:
            cache = audit.Lookups(db)
            spotify = Mock(credentials=("client", "secret"), market="US", age=7 * audit.DAY, requests_made=0)
            rows = [row(), row(title="Another")]
            with patch.object(audit, "check_record", side_effect=audit.LookupError("HTTP 429", 429, 3600)) as check:
                result = audit.check_library(rows, spotify, cache)
                self.assertEqual(check.call_count, 1)
                self.assertEqual([item["status"] for item in rows], ["spotify_error", "spotify_unchecked"])
                again = audit.check_library([row()], spotify, cache)
                self.assertEqual(check.call_count, 1)
                self.assertIn("cooldown", again["spotify_notes"])
            self.assertEqual(result["spotify_notes"], "HTTP 429")

    def test_missing_metadata_is_kept_for_review_and_local_path_is_reported(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            record = audit.local_record(root / "Unknown.mp3", root, metadata(
                titles=[], artists=[], error="Could not read audio metadata", duration_ms=0))
            self.assertEqual(record["status"], "metadata_review")
            audit.write_reports(root, [record, row(status="spotify_listed"), row(status="spotify_no_match")], {})
            with (root / "on_spotify.csv").open(encoding="utf-8-sig", newline="") as f:
                records = list(csv.DictReader(f))
            self.assertEqual([item["path"] for item in records], ["/music/example.mp3"])
            with (root / "review.csv").open(encoding="utf-8-sig", newline="") as f:
                self.assertEqual([item["status"] for item in csv.DictReader(f)], ["metadata_review"])

    def test_dismissal_hides_only_the_reviewed_file_and_candidate_pair(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            first = row(status="spotify_different_duration", spotify_url="https://open.spotify.com/track/ExampleA")
            second = {**first, "spotify_url": "https://open.spotify.com/track/ExampleB"}
            dismissals = root / "review-dismissals.txt"
            dismissals.write_text(f"# ignored\n{first['path']} | {first['spotify_url']}\n", encoding="utf-8-sig")
            summary = {}
            audit.write_reports(root, [first, second], summary, audit.load_review_dismissals(dismissals))
            with (root / "review.csv").open(encoding="utf-8-sig", newline="") as report:
                self.assertEqual([entry["spotify_url"] for entry in csv.DictReader(report)], [second["spotify_url"]])
            self.assertTrue(first["review_dismissed"])
            self.assertEqual(summary["review_dismissed"], 1)

    def test_album_tracks_are_paginated_and_can_match_without_search(self):
        with closing(sqlite3.connect(":memory:")) as db:
            cache = audit.Lookups(db)
            spotify = audit.CachedSpotify(None, ("client", "secret"), "US", cache)
            spotify.get_catalog = Mock(side_effect=[{"items": [spotify_item("Other Song")], "next": "page"},
                                                    {"items": [spotify_item()], "next": None}])
            local = row()
            audit.check_library([local], spotify, cache, album_ids=["album"])
            self.assertEqual(spotify.get_catalog.call_args.args[2]["offset"], 1)
            self.assertEqual(local["status"], "spotify_listed")
            self.assertIn("supplied Spotify album", local["spotify_evidence"])

    def test_album_filename_and_tipper_uploader_tag_are_normalized_for_search(self):
        root = Path("/music")
        untitled_tags = metadata(titles=[], artists=[])
        numbered = audit.local_record(root / "Tipper/Tipper - Cloaked - 01 Goldilocks Zone.flac", root, untitled_tags)
        tagged = audit.local_record(root / "Tippermusic/Dead Soon.mp3", root, metadata(titles=["Dead Soon"], artists=["Tippermusic"]))
        self.assertEqual((numbered["title"], numbered["owner_keys"]), ("Goldilocks Zone", ["tipper"]))
        self.assertEqual(tagged["owner_keys"], ["tipper"])

    def test_mp3_suffix_falls_back_to_container_detection_and_empty_file_is_explained(self):
        with TemporaryDirectory() as temp:
            file = Path(temp) / "demo.mp3"
            file.touch()
            self.assertIn("0 bytes", audit.audio_metadata(file)["error"])
            file.write_bytes(b"sample")
            audio = SimpleNamespace(info=SimpleNamespace(length=168.469), tags={})
            with patch.object(audio_metadata, "MP3", side_effect=audio_metadata.MutagenError("bad MP3")), patch.object(audio_metadata, "File", return_value=audio):
                self.assertEqual(audit.audio_metadata(file)["duration_ms"], 168_469)

    def test_scan_only_entry_point_preserves_audio_and_uses_no_network(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            music, offline = base / "music", base / "offline"
            music.mkdir()
            offline.mkdir()
            file = music / "Song.mp3"
            file.write_bytes(b"fixture")
            with patch.object(audit, "audio_metadata", return_value=metadata()), patch.object(audit, "CachedSpotify") as spotify:
                result = audit.main(["--music-dir", str(music), "--offline-dir", str(offline),
                                     "--report-dir", str(base / "reports"), "--scan-only"])
            self.assertEqual(result, 0)
            spotify.assert_not_called()
            self.assertEqual(file.read_bytes(), b"fixture")
            report, = (base / "reports").glob("*/all_files.csv")
            with report.open(encoding="utf-8-sig", newline="") as f:
                self.assertEqual([item["status"] for item in csv.DictReader(f)], ["spotify_unchecked"])


if __name__ == "__main__":
    main()
