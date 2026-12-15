import sqlite3
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from find_local_tracks_on_spotify import CachedSpotify
from find_missed_soundcloud_releases import DAY, LookupError, Lookups, SpotifyCatalog


class SpotifyRefreshTests(TestCase):
    def test_weekly_grace_reuses_results_after_seven_days(self):
        with sqlite3.connect(":memory:") as db:
            cache = Lookups(db)
            with patch("find_missed_soundcloud_releases.time.time", return_value=0):
                cache.put("local:search:v1:US:track:test", [])
            with patch("find_missed_soundcloud_releases.time.time", return_value=7 * DAY + 60):
                spotify = CachedSpotify(Mock(), ("id", "secret"), "US", cache, cache_days=8)
                self.assertEqual(spotify.search("track:test"), [])
                self.assertEqual(spotify.requests_made, 0)
                self.assertIsNone(cache.get("local:search:v1:US:track:test", 7 * DAY))

    def test_personal_quota_response_is_never_retried(self):
        session = MagicMock()
        response = session.request.return_value.__enter__.return_value
        response.status_code = 429
        response.headers = {"Retry-After": "2"}
        response.json.return_value = {"error": {"reason": "QUOTA_EXCEEDED"}}
        spotify = SpotifyCatalog(session, ("id", "secret"), "US")
        with self.assertRaisesRegex(LookupError, "quota exceeded") as exc:
            spotify.request("GET", "https://api.spotify.com/v1/search", "search")
        self.assertEqual(exc.exception.retry_after, 2)
        session.request.assert_called_once()
