# Audit reports and cache reference

Both scripts rescan the configured paths and create a new report folder under `.artist-release-audit/` each run. The timestamp includes the local UTC offset and an audit suffix. Keep the report root stable for cache reuse. The default audit root, old `.local-spotify-audit/` cache root, `.env`, and default `artist_list.txt` are Git-ignored.

| Evidence | Where it comes from | When it refreshes |
| --- | --- | --- |
| Audio tags and duration | The shared metadata table in `local-spotify-lookups.sqlite3` | Reused if path, size, and modification time agree. `--rescan` rereads tags. Deleted files drop out of future scans. |
| Downloader ID history | `downloaded_songs.txt` in `--history-dir`, `--offline-dir`, or `./downloads` | Read every missed-release run unless `--no-history` is set. |
| Downloader title history | `download_log.txt` in the same folder | Read independently of the ID archive, with the same refresh behavior. |
| SoundCloud catalog | Public profile listings and bounded searches, stored in `lookups.sqlite3` | Reused for a day. `--refresh-soundcloud` fetches again. |
| Spotify catalog | Market-specific provider evidence in each audit's lookup database | Reused for seven days. `--refresh-spotify` fetches again. |
| Dismissals | `review-dismissals.txt` for local file review and `soundcloud-dismissals.txt` for missed uploads | Read every run from the report root or your explicit file argument. |

`id_history=True` means the downloader recorded the upload's provider and track ID as `soundcloud <id>`. `title_history=True` means the downloader recorded the normalized title and uploader. Either record can survive a file move or deletion. `local_evidence` shows the file the scan located. `history_only` means a history entry exists for an upload whose file could not be located. The local Spotify audit starts from paths and uses neither history.

For any inventory or export, keep the per-run timestamp, market, path coverage, status, and evidence with each result. Inspect `summary.json` for issues and `review.csv` for pending checks. A successful process exit can accompany intentional batching or partial coverage. Keep whole reports and SQLite caches private when they include your file paths, artist list, or download history.
