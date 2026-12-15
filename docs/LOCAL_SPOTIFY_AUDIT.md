# Find your local recordings on Spotify

```text
python find_local_tracks_on_spotify.py --music-dir "path/to/music" --offline-dir downloads --spotify-env .env
```

Run from the checkout after installing `requirements.txt`. Supply the folders you want to scan. With neither option, the script scans `./downloads`. Set `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` in your environment or pass a local `.env` as shown. The `SPOTIPY_` names work too. The U.S. catalog is the default. Use `--market GB` to check the U.K., for example.

## Try a smaller run

```text
python find_local_tracks_on_spotify.py --offline-dir downloads --scan-only
python find_local_tracks_on_spotify.py --offline-dir downloads --spotify-env .env --spotify-limit 10
python -m unittest discover -s tests -p test_local_tracks_on_spotify.py -v
```

The first command inventories local files without a Spotify connection. The second caps new recording checks at ten and reuses any cached results. Add `--artist "Artist Name"` to narrow a report by local artist credits. Each run still walks the configured folders.

## Read the output

The terminal prints the run folder under `.artist-release-audit/`. Open these files to follow a match from your drive to the catalog.

| File | What to check |
| --- | --- |
| `on_spotify.csv` | Full local file path, Spotify link, durations, and evidence for each match. Multiple copies appear as separate rows. |
| `review.csv` | Possible matches, versions over 10 seconds apart, listings with playback restrictions, unreadable metadata, and pending or failed checks. |
| `no_match.csv` | Completed searches that found no matching version in the chosen market. |
| `all_files.csv` | Every selected path, including dismissed review rows and titles without searchable text or an ISRC. |
| `summary.json` | Folder coverage, scan timing, cache reuse, Spotify search requests, and counts by status. |

The audit compares titles, recording credits and duration. It preserves version words such as `Remix` and `VIP` and strips some promotional labels. An ISRC supplies another piece of evidence. A match describes catalog metadata and can still have different mastering or audio quality. If Mutagen cannot open a file as its named format, it tries to detect the actual container. FFprobe can supply a missing duration when available on PATH.

Copy a `dismiss_key` from `review.csv` into `.artist-release-audit/review-dismissals.txt`, one per line. A key applies to the path and recommended Spotify track or status. A plain full path hides any review issue for that path. Remove the key to restore the row on the next run. Use `--review-dismissals` for another file.

If you know which album contains a track, pass `--spotify-album` with its Spotify album URL or ID. Repeat the option for multiple albums or put one URL or ID per line in `.artist-release-audit/spotify-albums.txt`. Album tracks go through the same version matching rules.

## Repeat runs

Keep the same `--report-dir` for shared metadata and Spotify results. Add `--spotify-limit 200` to work in batches. `--rescan` rereads tags and `--refresh-spotify` forces fresh catalog checks. Ctrl+C during Spotify checks saves a partial report. Check `summary.json` and `review.csv` for coverage errors or pending results before interpreting counts. See the [cache and coverage reference](AUDIT_EVIDENCE.md).


## Scheduled refresh and failures

Both audits write `audit_outcome` in `summary.json`. Use this field with the
process exit code. A deliberate lookup budget can leave a partial report with
exit code 0. Provider and required input failures return a nonzero exit code.
The missed-release audit also reports SoundCloud profile coverage gaps and
missing download histories. A zero exit in a deliberately Spotify-free mode
applies to the sources requested for that run.

The Spotify lookup cache uses the original check timestamp. The default
seven-day window can expire just before a weekly run. Where appropriate for
your Spotify application, set `--spotify-cache-days 8` to give a weekly
schedule one day of slack, or use `--refresh-spotify` when you need a fresh
provider check. `--spotify-limit` bounds new checks for a catch-up run.
An expired cache or an explicit refresh can still take significantly longer.

Spotify Personal supports retrieving several catalog tracks by known Spotify
ID. These audits discover recording matches with text and ISRC search. The
batch endpoint cannot combine those queries, and Spotify counts each batched
item toward quota. Quota responses pause catalog calls in both audits when
they use the same report root and app credentials. Use Spotify evidence and
temporary caching only within the permissions and retention needs of your
application. See the [Personal API changelog](https://developer.spotify.com/personal/documentation/web-api/references/changes/december-2026),
[quota guidance](https://developer.spotify.com/personal/documentation/web-api/concepts/rate-limits-personal),
and [Developer Terms](https://developer.spotify.com/terms).
