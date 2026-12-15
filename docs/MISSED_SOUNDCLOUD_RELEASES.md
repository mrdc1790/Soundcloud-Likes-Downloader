# Find missed SoundCloud releases

```text
python find_missed_soundcloud_releases.py --artist-file artist_list.txt --music-dir "path/to/music" --offline-dir downloads --spotify-env .env
```

Create `artist_list.txt` in the current directory with one artist name per line. Blank lines and lines beginning with `#` are allowed. The audit resolves public SoundCloud profiles, walks their uploads, and checks up to 30 additional search results for each artist by default. It compares uploads with tagged audio, downloader history and the selected Spotify market. See [credentials and folder setup](../README.md#audit-commands).

## Try a smaller run

```text
python find_missed_soundcloud_releases.py --artist "Artist Name" --offline-dir downloads --skip-spotify
python find_missed_soundcloud_releases.py --artist "Artist Name" --offline-dir downloads --spotify-env .env --spotify-limit 5
python -m unittest discover -s tests -p test_missed_soundcloud_releases.py -v
```

Use a name already in the artist file. The first command tests SoundCloud, local file evidence and histories. Spotify-eligible rows stay pending until you run with credentials. Check `artists.csv` for ambiguous or unavailable profiles. Use `--profiles path/to/profiles.json` to resolve ambiguity with a JSON object mapping artist names to their known public profile URLs. Use a JSON array for artists with multiple profiles.

The downloader histories are read from `--offline-dir` or `./downloads` by default. Supply `--history-dir` if both files live elsewhere. If you are starting without download history, use `--no-history` to evaluate local files directly. When checking history, a missing file is reported as incomplete evidence. For paths, one folder is enough and the default with neither option is `./downloads`.

## Read the output

| File | What to check |
| --- | --- |
| `candidates.csv` | Uploads with no file or history match and no matching version returned by Spotify. |
| `review.csv` | Uncertain credits and matches, history hits with no file, missed coverage, and pending or failed Spotify checks. |
| `history_missing_local.csv` | Archive hits where the audit could not locate the file. |
| `previews_and_long_uploads.csv` | Labeled previews, uploads at most 30 seconds long, and uploads over `--max-duration` (default 20 minutes). `exclusion_reason` explains the decision. |
| `on_spotify.csv` | SoundCloud uploads with a matching Spotify release. |
| `all_tracks.csv` | Every captured upload, including dismissed IDs and the evidence recorded for them. |
| `artists.csv`, `summary.json` | Profile and folder coverage, timing, archive availability, and fresh or cached Spotify results. |

A Spotify search miss depends on the query and market. Public SoundCloud coverage depends on the profiles and bounded search the service returned. See the [report and cache reference](AUDIT_EVIDENCE.md).

## Dismiss an upload

Copy the `dismiss_key` from `candidates.csv` or `review.csv` into `.artist-release-audit/soundcloud-dismissals.txt`. A plain numeric SoundCloud `id` also works, including IDs copied from older reports. Put one key per line, with optional `#` comments. Rerun to apply it. A dismissal follows the upload ID through title changes, avoids new Spotify checks for that upload, and keeps it out of candidates and review. Find it in `all_tracks.csv` with `dismissed=True`. Remove the entry to restore it. Use `--dismissals path/to/dismissals.txt` for a different file.

## Recover a download

For a `history_only` row, check the SoundCloud URL and whether the file moved outside the audited roots. If you want the track again and have permission to download it, use the downloader's `--no-cache --limit 1` with the track URL and your desired output folder. Normal quality and existing-file checks still apply. See [the downloader history options](../README.md#download-history-the-same-two-caches).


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
