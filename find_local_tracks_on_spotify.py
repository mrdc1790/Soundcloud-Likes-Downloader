"""Report local audio files whose recording version can also be found on Spotify."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
import unicodedata

from requests import Session

from audio_audit_metadata import audio_metadata, iter_audio, open_metadata_cache
from find_missed_soundcloud_releases import (
    ARTIST_ALIASES, DAY, GENERIC_VERSIONS, ROOT, TITLE_DASH, TITLE_SECTIONS,
    VERSION, LookupError, Lookups, SpotifyCatalog, artist_key, clean_title, credit_keys,
    add_library_arguments, create_report_directory, library_roots, positive_int, report_csv, spotify_credentials,
    spotify_cooldown_key, match_title_forms, text_key, title_credits, title_forms, without_slash_credit,
)


VERSION_CREDIT = re.compile(rf"{VERSION.pattern}|\bversion\b", re.I)
COLLABORATION = re.compile(r"\s+(?:x|vs\.?|feat\.?|ft\.?|with)\s+|[,;&/]", re.I)
MATCHED = {"spotify_listed", "spotify_listed_unavailable"}
MAX_DURATION_DELTA_MS = 10_000
NUMBERED_ALBUM_FILE = re.compile(r"\s+[-–—]\s+\d{1,3}[. ]+(.+)$")
FIELDS = (
    "path", "root", "artist", "title", "status", "duration_ms", "isrc", "metadata_source",
    "spotify_url", "spotify_title", "spotify_artists", "spotify_duration_ms", "duration_delta_ms", "spotify_evidence",
    "spotify_market", "spotify_checked_at", "notes", "dismiss_key", "review_dismissed",
)


def credited_artists(*labels):
    return {artist_key(name) for label in labels for name in COLLABORATION.split(unicodedata.normalize("NFKC", label))
            if name.strip()}


def version_details(title, known_artists):
    parts = TITLE_SECTIONS.findall(title)
    outside_brackets = TITLE_SECTIONS.sub("", title).strip()
    suffix = TITLE_DASH.split(outside_brackets)
    if len(suffix) > 2 or (len(suffix) == 2 and not credit_keys(suffix[0]) & known_artists):
        parts.append(suffix[-1])
    owners = set()
    for part in parts:
        if marker := VERSION_CREDIT.search(part):
            names = part[:marker.start()].strip() or part[marker.end():].strip()
            owners.update(credited_artists(names))
    markers = {marker.casefold() for marker in VERSION_CREDIT.findall(title)}
    return owners - GENERIC_VERSIONS, markers


def local_record(path, root, metadata):
    filename_title = clean_title(path.name)
    title = clean_title(next(iter(metadata["titles"]), filename_title))
    # yt-dlp tags can identify the uploader. The title can supply additional artist/version credits.
    labels = metadata["artists"] or metadata["albumartists"]
    source = "Audio tags" if labels else "Filename/folder inference"
    prefix = TITLE_DASH.split(title, maxsplit=1)
    if not labels and len(prefix) == 2:
        labels = [prefix[0]]
    if not labels and len(path.relative_to(root).parts) > 1:
        labels = [path.relative_to(root).parts[0]]
    if not metadata["titles"] and (numbered := NUMBERED_ALBUM_FILE.search(title)):
        title = numbered[1]
    labels = [ARTIST_ALIASES.get(text_key(label).replace(" ", ""), label) for label in labels]
    labels = list(dict.fromkeys(labels))
    tag_keys = credit_keys(*labels)
    tagged_owners = credited_artists(*labels)
    tag_remixers, tag_markers = version_details(title, tag_keys)
    file_remixers, file_markers = version_details(filename_title, tag_keys)
    relative = path.relative_to(root).parts
    folder_owner = artist_key(relative[0]) if len(relative) > 1 else ""
    owners = tag_remixers or file_remixers or ({folder_owner} if folder_owner in tag_keys else tagged_owners)
    artists = tag_keys | owners
    versions, primary = title_credits(title, artists)
    artists |= versions | primary
    title = without_slash_credit(title, artists)
    isrc = next((value.upper() for value in metadata["isrcs"]
                 if re.fullmatch(r"[A-Za-z]{2}[A-Za-z0-9]{3}\d{7}", value)), "")
    status, notes = "spotify_unchecked", ""
    if metadata["error"] or not metadata["duration_ms"]:
        status, notes = "metadata_review", metadata["error"] or "Local audio duration is unavailable"
    elif not owners:
        status, notes = "metadata_review", "Could not identify the local recording artist"
    elif not text_key(title) and not isrc:
        status, notes = "spotify_unsearchable", "No searchable title or ISRC for Spotify lookup"
    return {
        "path": str(path), "root": str(root), "artist": " | ".join(labels), "title": title,
        "duration_ms": metadata["duration_ms"], "isrc": isrc, "metadata_source": source,
        "status": status, "notes": notes, "artist_keys": sorted(artists), "owner_keys": sorted(owners),
        "version_markers": sorted(tag_markers or file_markers),
    }


def scan_library(roots, db, *, rescan=False, rows=None):
    rows = rows if rows is not None else []
    errors = []
    hits = 0
    started = time.monotonic()
    for root, path, metadata, _, reused in iter_audio(roots, db, errors, rescan=rescan, reader=audio_metadata):
        hits += reused
        rows.append(local_record(path, root, metadata))
        if len(rows) % 500 == 0:
            print(f"Scanned {len(rows)} audio files ({hits} cached), {time.monotonic() - started:.0f}s.", flush=True)
    print(f"Scan finished: {len(rows)} files, {hits} cached, {time.monotonic() - started:.1f}s.", flush=True)
    return rows, errors, hits


class CachedSpotify(SpotifyCatalog):
    def __init__(self, session, credentials, market, cache, *, refresh=False, cache_days=7):
        super().__init__(session, credentials, market)
        self.cache = cache
        self.age = 0 if refresh else cache_days * DAY
        self.requests_made = 0
        self.current_searches = {}

    def album_tracks(self, album_id):
        key = f"local:album:v1:{self.market}:{album_id}"
        items = self.cache.get(key, self.age)
        if items is not None:
            return items
        items, offset = [], 0
        while True:
            page = self.get_catalog(f"albums/{album_id}/tracks", "album tracks", {"offset": offset, "limit": 10})
            tracks = page.get("items")
            if not isinstance(tracks, list) or (page.get("next") and not tracks):
                raise LookupError("Unexpected Spotify album response")
            items.extend(tracks)
            self.requests_made += 1
            if not page.get("next"):
                break
            offset += len(tracks)
        self.cache.put(key, items)
        return items

    def search(self, query):
        key = f"local:search:v1:{self.market}:{query}"
        if key in self.current_searches:
            return self.current_searches[key]
        saved = self.cache.get(key, self.age)
        if saved is not None:
            return saved
        items = super().search(query)
        # Keep only the catalog fields used by matching and the report.
        items = [{key: item.get(key) for key in (
            "id", "name", "artists", "duration_ms", "external_ids", "is_playable", "restrictions", "is_local")}
            for item in items]
        self.cache.put(key, items)
        self.current_searches[key] = items
        self.requests_made += 1
        return items


def lookup_key(row, market):
    identity = [row[key] for key in ("title", "artist", "artist_keys", "owner_keys", "version_markers", "duration_ms", "isrc")]
    return f"local:result:v3:{market}:{json.dumps(identity)}"


def assess_candidate(row, items):
    owners = set(row["owner_keys"])
    artists = set(row["artist_keys"])
    local_title = row["title"]
    forms = match_title_forms(local_title, artists)
    prefix = TITLE_DASH.split(TITLE_SECTIONS.sub("", local_title), maxsplit=1)
    original_credits = credited_artists(*row["artist"].split(" | ")) - owners
    if len(prefix) == 2:
        original_credits |= credited_artists(prefix[0]) - owners
    required_markers = set(row["version_markers"])
    best = None
    for item in items:
        if not item.get("id") or item.get("is_local"):
            continue
        title = item.get("name") or ""
        credits = [artist["name"] for artist in item.get("artists") or () if artist.get("name")]
        credited = credit_keys(*credits)
        remixers, markers = version_details(title, credited)
        candidate_isrc = (item.get("external_ids") or {}).get("isrc") or ""
        same_isrc = bool(row["isrc"] and row["isrc"] == candidate_isrc.upper())
        same_title = bool(forms & match_title_forms(title, credited))
        if not (same_title or same_isrc):
            continue
        # A named remix in the Spotify title can establish the credit if its original
        # artist also agrees. A generic name in the title alone can be a different artist.
        supported_owners = credited | (remixers if original_credits & credited else set())
        if not owners <= supported_owners:
            if same_isrc and best is None:
                best = {"status": "spotify_no_match", "spotify_evidence":
                        f"Spotify returned the same ISRC on a track with different artist credits ({', '.join(credits) or 'none'})."}
            continue
        if required_markers and not required_markers <= markers:
            continue
        duration = item.get("duration_ms")
        delta = abs(row["duration_ms"] - duration) if duration else None
        details = {"spotify_url": f"https://open.spotify.com/track/{item['id']}",
                   "spotify_title": title, "spotify_artists": ", ".join(credits),
                   "spotify_duration_ms": duration, "duration_delta_ms": delta}
        if same_title and delta is not None and delta <= MAX_DURATION_DELTA_MS:
            status = "spotify_listed_unavailable" if item.get("is_playable") is False or item.get("restrictions") else "spotify_listed"
            evidence = f"Title and artist agree. Duration differs by {delta / 1000:.3f} s."
            if same_isrc:
                evidence += " ISRC agrees."
            if status == "spotify_listed_unavailable":
                evidence += " Spotify reports a playback restriction in this market."
            result = {**details, "status": status, "spotify_evidence": evidence}
            if status == "spotify_listed":
                return result
        elif same_title and delta is not None:
            evidence = f"Title and artist agree. Duration differs by {delta / 1000:.3f} s (over 10 s)."
            if same_isrc:
                evidence += " ISRC agrees despite the duration difference."
            result = {**details, "status": "spotify_different_duration", "spotify_evidence": evidence}
        else:
            evidence = "ISRC and artist agree, but the titles differ." if not same_title else "Title and artist agree. Spotify duration is unavailable."
            if not same_title and delta is not None:
                evidence += f" Duration differs by {delta / 1000:.3f} s."
            result = {**details, "status": "spotify_possible", "spotify_evidence": evidence}
        best = prefer_result(best, result)
    return best


def prefer_result(previous, candidate):
    rank = {"spotify_no_match": 0, "spotify_possible": 1, "spotify_different_duration": 2,
            "spotify_listed_unavailable": 3, "spotify_listed": 4}
    if candidate is None:
        return previous
    if previous is None or rank[candidate["status"]] > rank[previous["status"]]:
        return candidate
    if candidate["status"] == previous["status"] == "spotify_different_duration":
        return min((previous, candidate), key=lambda result: result["duration_delta_ms"])
    return previous


def check_record(row, spotify, *, artist_search=False):
    artists = set(row["artist_keys"])
    _, title = title_forms(row["title"], artists)
    title = text_key(title)
    queries = [f"isrc:{row['isrc']}"] if row["isrc"] else []
    # Search the version title across artists so remix credits in titles are also discoverable.
    if title:
        queries.append(f"track:{title}")
    if not queries:
        return {"status": "spotify_unsearchable", "notes": "No searchable title or ISRC for Spotify lookup"}
    possible = None
    use_artist_filter = False
    for query in queries:
        items = spotify.search(query)
        if query.startswith("track:"):
            use_artist_filter = len(items) == 10 or any(text_key(item.get("name") or "") == title for item in items)
        result = assess_candidate(row, items)
        if result and result["status"] in MATCHED:
            return result
        possible = prefer_result(possible, result)
    # Spotify may return the same title by other artists even on a short result page.
    if title and (use_artist_filter or artist_search) and row["artist"]:
        artist = row["artist"].split(" | ")[0]
        result = assess_candidate(row, spotify.search(f"track:{title} artist:{text_key(artist)}"))
        possible = prefer_result(possible, result)
    return possible or {"status": "spotify_no_match", "spotify_evidence": "Spotify search found no match for the local title, artist and version"}


def check_library(rows, spotify, cache, limit=None, *, album_ids=(), artist_search=False):
    checked, reused = 0, 0
    current_results = {}
    cooldown_key = spotify_cooldown_key(spotify.credentials)
    until = cache.get(cooldown_key, 365 * DAY) or 0
    problem = "Spotify cooldown active. Rerun after " + datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds") if until > time.time() else ""
    album_tracks = defaultdict(list)
    if not problem:
        try:
            for album_id in album_ids:
                for item in spotify.album_tracks(album_id):
                    for artist in credit_keys(*(credit["name"] for credit in item.get("artists") or () if credit.get("name"))):
                        album_tracks[artist].append(item)
        except LookupError as error:
            problem = str(error)
            if error.status == 429:
                cache.put(cooldown_key, time.time() + max(1, error.retry_after or 60))
    for row in rows:
        row["spotify_market"] = spotify.market
    pending = [row for row in rows if row["status"] == "spotify_unchecked"]
    suffix = ":artist-search" if artist_search else ""
    keyed_rows = [(lookup_key(row, spotify.market) + suffix, row) for row in pending]
    if limit is not None and not problem:
        keyed_rows.sort(key=lambda entry: cache.checked_at(entry[0]))
    for key, row in keyed_rows:
        album_candidates = {item["id"]: item for artist in row["artist_keys"] for item in album_tracks.get(artist, ()) if item.get("id")}
        album_result = assess_candidate(row, album_candidates.values()) if album_candidates else None
        if album_result and album_result["status"] == "spotify_no_match":
            album_result = None
        if album_result:
            album_result["spotify_evidence"] += " Found through a supplied Spotify album."
            album_result["spotify_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if album_result and album_result["status"] == "spotify_listed":
            row.update(album_result)
            continue
        saved = current_results.get(key) or cache.get(key, spotify.age)
        if saved is not None:
            row.update(prefer_result(saved, album_result))
            reused += 1
            continue
        if problem or (limit is not None and checked >= limit):
            if album_result:
                row.update(album_result)
            continue
        try:
            result = check_record(row, spotify, artist_search=artist_search)
        except LookupError as error:
            row.update(status="spotify_error", spotify_evidence=str(error))
            problem = str(error)
            if error.status == 429:
                cache.put(cooldown_key, time.time() + max(1, error.retry_after or 60))
            continue
        result["spotify_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cache.put(key, result)
        current_results[key] = result
        row.update(prefer_result(result, album_result))
        checked += 1
        if checked % 100 == 0:
            print(f"Spotify checked {checked} new recordings, reused {reused} file results.", flush=True)
    return {"new_recording_checks": checked, "reused_file_results": reused, "spotify_search_requests": spotify.requests_made,
            "spotify_notes": problem}


def read_list_file(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def load_review_dismissals(path):
    return {normalize_dismissal(line) for line in read_list_file(path)}


def normalize_dismissal(line):
    path, separator, candidate = line.partition(" | ")
    return os.path.normcase(path) + separator + candidate


def write_reports(directory, rows, summary, dismissals=frozenset()):
    review = []
    for row in rows:
        if not row.get("spotify_evidence") and not row.get("notes"):
            row["notes"] = "Spotify lookup not run yet" if row["status"] == "spotify_unchecked" else row["status"]
        if row["status"] in {"spotify_listed", "spotify_no_match", "spotify_unsearchable"}:
            continue
        key = f"{row['path']} | {row.get('spotify_url') or row['status']}"
        row["dismiss_key"] = key
        row["review_dismissed"] = normalize_dismissal(key) in dismissals or normalize_dismissal(row["path"]) in dismissals
        if not row["review_dismissed"]:
            review.append(row)
    report_csv(directory / "all_files.csv", rows, FIELDS)
    report_csv(directory / "on_spotify.csv", (row for row in rows if row["status"] == "spotify_listed"), FIELDS)
    report_csv(directory / "no_match.csv", (row for row in rows if row["status"] == "spotify_no_match"), FIELDS)
    report_csv(directory / "review.csv", review, FIELDS)
    summary["statuses"] = dict(Counter(row["status"] for row in rows))
    summary["reported_files"] = len(rows)
    summary["review_dismissed"] = sum(bool(row.get("review_dismissed")) for row in rows)
    (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def open_cache(base):
    return open_metadata_cache(base, ROOT)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    add_library_arguments(cli)
    cli.add_argument("--report-dir", type=Path, default=ROOT / ".artist-release-audit")
    cli.add_argument("--spotify-env", type=Path, help="existing .env containing Spotify client credentials")
    cli.add_argument("--market", type=str.upper, default="US")
    cli.add_argument("--artist", action="append", help="filter local artist credits (repeatable; artist_list.txt is unused)")
    cli.add_argument("--spotify-album", action="append", default=[], help="Spotify album URL or ID to check directly (repeatable)")
    cli.add_argument("--review-dismissals", type=Path, help="text file with review keys to suppress (default: review-dismissals.txt in the report root)")
    cli.add_argument("--spotify-limit", type=positive_int, help="maximum new recording checks this run")
    cli.add_argument("--scan-only", action="store_true", help="inventory the configured folders without Spotify requests")
    cli.add_argument("--rescan", action="store_true", help="reread metadata for unchanged files")
    cli.add_argument("--spotify-cache-days", type=positive_int, default=7,
                     help="maximum age of reusable Spotify evidence (default 7 days)")
    cli.add_argument("--refresh-spotify", action="store_true", help="refresh Spotify evidence without reusing saved checks")
    args = cli.parse_args(argv)
    if not re.fullmatch(r"[A-Z]{2}", args.market):
        cli.error("--market must be a two-letter country code")
    try:
        credentials = spotify_credentials(args.spotify_env.expanduser() if args.spotify_env else None) if not args.scan_only else ()
    except (OSError, ValueError) as error:
        cli.error(str(error))
    if not args.scan_only and not all(credentials):
        cli.error("Supply --spotify-env or set SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET")
    roots = library_roots(args.music_dir, args.offline_dir)
    base = args.report_dir.expanduser().resolve()
    dismissals_path = args.review_dismissals or base / "review-dismissals.txt"
    try:
        dismissals = load_review_dismissals(dismissals_path.expanduser())
        configured_albums = [] if args.scan_only else read_list_file(base / "spotify-albums.txt")
    except (OSError, UnicodeError) as error:
        cli.error(str(error))
    album_ids = []
    for album in [*configured_albums, *args.spotify_album]:
        match = re.fullmatch(r"(?:https://open\.spotify\.com/album/|spotify:album:)?([A-Za-z0-9]{22})(?:\?[^\s]*)?", album)
        if not match:
            cli.error(f"Invalid Spotify album URL or ID: {album}")
        album_ids.append(match[1])
    base.mkdir(parents=True, exist_ok=True)
    directory = create_report_directory(base, "local-spotify")
    summary = {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market": args.market,
               "spotify_album_ids": list(dict.fromkeys(album_ids))}
    started = time.monotonic()
    rows = []
    interrupted = False
    with closing(open_cache(base)) as db, Session() as session:
        cache = Lookups(db)
        try:
            rows, errors, hits = scan_library(roots, db, rescan=args.rescan, rows=rows)
            summary.update(audio_roots={str(root): sum(row["root"] == str(root) for row in rows) for root in roots},
                           scan_errors=errors, cached_metadata_files=hits, scan_seconds=round(time.monotonic() - started, 2))
            if args.artist:
                wanted = {artist_key(name) for name in args.artist}
                rows = [row for row in rows if wanted & set(row["artist_keys"])]
            if not args.scan_only:
                spotify = CachedSpotify(session, credentials, args.market, cache, refresh=args.refresh_spotify,
                                       cache_days=args.spotify_cache_days)
                print(f"Checking Spotify for {sum(row['status'] == 'spotify_unchecked' for row in rows)} file occurrences.", flush=True)
                summary.update(check_library(rows, spotify, cache, args.spotify_limit,
                                             album_ids=summary["spotify_album_ids"], artist_search=bool(args.artist)))
        except KeyboardInterrupt:
            interrupted = True
            summary["spotify_notes"] = "Interrupted. Completed lookup results are cached for a repeat run."
    summary["audit_outcome"] = "partial" if (
        interrupted or summary.get("scan_errors") or summary.get("spotify_notes")
        or (not args.scan_only and any(row["status"] == "spotify_unchecked" for row in rows))
    ) else "completed"
    summary.update(elapsed_seconds=round(time.monotonic() - started, 2),
                   finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    write_reports(directory, rows, summary, dismissals)
    print(f"{len(rows)} files, {summary['statuses'].get('spotify_listed', 0)} on Spotify. Reports: {directory}", flush=True)
    if summary.get("spotify_notes"):
        print(summary["spotify_notes"], flush=True)
    if interrupted:
        return 130
    return 1 if summary.get("scan_errors") or summary.get("spotify_notes") else 0


if __name__ == "__main__":
    raise SystemExit(main())
