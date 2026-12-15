"""Find public SoundCloud uploads missing from the local collection and Spotify search."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
from urllib.parse import urlsplit

from requests import RequestException, Session
from yt_dlp import YoutubeDL
from yt_dlp.extractor.soundcloud import SoundcloudUserIE
from yt_dlp.utils import DownloadError, ExtractorError

from audio_audit_metadata import LOCAL_EXTENSIONS, iter_audio, open_metadata_cache
from downloader_cli import Defaults, legacy_id, positive_int, read_title_history


ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = Path(Defaults().output)
PROFILE_HOSTS = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
TRACK_ID = re.compile(r"(?:soundcloud:tracks:)?([0-9]+)\Z")
FILE_ID = re.compile(r"\s*\[([0-9]{6,})\]\s*$")
CREDITS = re.compile(r"\s+(?:x|and|vs\.?|feat\.?|ft\.?|with)\s+|[,;&/]", re.I)
TITLE_DASH = re.compile(r"\s+[-–—−]\s*|\s*[-–—−]\s+")
VERSION = re.compile(r"\b(?:remix|flip|edit|vip|bootleg|rework|refix|mashup|reboot|redo|cover|dub|mix)\b", re.I)
TITLE_SECTIONS = re.compile(r"[\[({]([^\])}]+)[\])}]")
NAMED_VERSION = re.compile(r"^\s*[^\[({]+\s+[\[({][^\])}]*\b(?:remix|flip|edit|bootleg|rework|refix|reboot|redo)\b", re.I)
FEATURE = re.compile(r"^(feat(?:uring)?\.?|ft\.?|w/|with)\s+(.+)$", re.I)
FEATURE_SUFFIX = re.compile(r"\s+(?:[-–—]\s+)?(?:feat(?:uring)?\.?|ft\.?|w/)\s+([^\[({\])}]+)$", re.I)
PROMO = re.compile(r"\s*(?:[-–—|*]+\s*)?[\[(*]+\s*(?:free\s*(?:dl|d/l|download)|out now|out on [^\])]+)\s*[\])\s*]+$", re.I)
PROMOTIONAL = re.compile(
    r"^(?:free\s*(?:dl|d/l|download)(?:\s.*)?|.*\bpremiere|out now|out on .+)$", re.I)
PREVIEW = re.compile(r"(?:^|[\[(\s])(?:preview|teaser|snippet|(?:mix|set) cut)(?:$|[\])\s])", re.I)
SHORT_UPLOAD_MS = 30_000
GENERIC_VERSIONS = {"original", "extended", "club", "radio", "festival", "album", "live", "vip", "alternate", "dnb", "dubstep"}
DAY = 86400
HISTORY_ONLY_SPOTIFY_EVIDENCE = "Spotify lookup skipped because a download history matched"
ARTIST_ALIASES = {"tippermusic": "Tipper"}


def create_report_directory(base, audit_name, *, now=None):
    stamp = now or datetime.now().astimezone()
    name = f"{stamp:%Y-%m-%d_%H-%M-%S_%z}-{audit_name}"
    base.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        suffix = f"-{number:02d}" if number > 1 else ""
        directory = base / (name + suffix)
        try:
            directory.mkdir()
            return directory
        except FileExistsError:
            number += 1


def add_library_arguments(cli):
    cli.add_argument("--music-dir", type=Path, help="organized music library")
    cli.add_argument("--offline-dir", type=Path, help="download staging folder (both omitted: scan ./downloads)")


def library_roots(music_dir, offline_dir):
    configured = [path for path in (music_dir, offline_dir) if path is not None]
    return list(dict.fromkeys(path.expanduser().resolve() for path in (configured or [OUTPUT_DIR])))


def text_key(value):
    value = unicodedata.normalize("NFKD", value).casefold().replace("&", " and ")
    value = "".join(c for c in value if not unicodedata.combining(c) and c not in "'’‘ʼ")
    return " ".join(re.findall(r"[^\W_]+", value))


def artist_key(value):
    key = text_key(value).replace(" ", "")
    return ARTIST_ALIASES.get(key, key).casefold()


def credit_keys(*labels):
    return {key for label in labels for name in (label, *CREDITS.split(unicodedata.normalize("NFKC", label))) if (key := artist_key(name))}


def soundcloud_url(value, *, profile=False):
    try:
        url = urlsplit(value.strip())
        if url.scheme not in {"https", "http"} or url.hostname not in PROFILE_HOSTS:
            return ""
    except ValueError:
        return ""
    path = url.path.strip("/").lower()
    if profile:
        path = path.removesuffix("/tracks")
    pattern = r"[a-z0-9_-]+" if profile else r"[a-z0-9_-]+/[a-z0-9_-]+"
    return f"https://soundcloud.com/{path}" if re.fullmatch(pattern, path) else ""


def clean_title(title):
    title = unicodedata.normalize("NFKC", title).strip()
    while (extension := Path(title).suffix.lower()) in LOCAL_EXTENSIONS:
        title = title[:-len(extension)]
    title = FILE_ID.sub("", title).strip()
    return TITLE_SECTIONS.sub(
        lambda section: "" if PROMOTIONAL.fullmatch(section[1].strip()) and not VERSION.search(section[1]) else section[0], title).strip()


def without_slash_credit(title, artists):
    parts = re.split(r"\s+[/⧸]\s+", title, maxsplit=1)
    return parts[1].strip() if len(parts) == 2 and artist_key(parts[0]) in artists else title


def title_forms(title, artists):
    cleaned = without_slash_credit(clean_title(title), artists)
    while shorter := PROMO.sub("", cleaned).strip():
        if shorter == cleaned:
            break
        cleaned = shorter
    def remove_feature(section):
        match = FEATURE.fullmatch(section[1].strip())
        if match and not VERSION.search(match[2]):
            if match[1].casefold() != "with" or credit_keys(match[2]) & artists:
                return ""
        return section[0]

    shortened = TITLE_SECTIONS.sub(remove_feature, cleaned)
    if (suffix := FEATURE_SUFFIX.search(shortened)) and not VERSION.search(suffix[1]):
        shortened = shortened[:suffix.start()]
    forms = {text_key(cleaned), text_key(shortened)} - {""}
    preferred = shortened.strip() or cleaned
    parts = TITLE_DASH.split(preferred, maxsplit=1)
    if len(parts) == 2 and (credit_keys(parts[0]) & artists or NAMED_VERSION.search(parts[1])):
        preferred = parts[1].strip()
        forms.add(text_key(preferred))
    return forms, preferred


def match_title_forms(title, artists):
    # A dash inside a sample or mashup credit cannot start a separate title.
    title = TITLE_SECTIONS.sub(lambda part: TITLE_DASH.sub(" ", part[0]), title)
    forms, _ = title_forms(title, artists)
    # Some editions use a slash where others use a dash between title segments.
    if re.search(r"\s+[/／]\s+", title):
        forms |= title_forms(re.sub(r"\s+[/／]\s+", " - ", title), artists)[0]
    return forms


def title_credits(title, known_artists):
    title = unicodedata.normalize("NFKC", title)
    parts = TITLE_DASH.split(title)
    prefix = credit_keys(parts[0]) if len(parts) > 1 else set()
    sections = TITLE_SECTIONS.findall(title)
    if len(parts) > 2 or (len(parts) == 2 and not prefix & known_artists):
        sections.append(parts[-1])
    versions = set()
    for section in sections:
        if version := VERSION.search(section):
            versions |= credit_keys(section[:version.start()], section[version.end():])
    versions = {key for key in versions - GENERIC_VERSIONS if not key.isdecimal()}
    return versions, prefix if not versions else set()


def close_duration(left, right):
    return bool(left and right and abs(left - right) <= max(4000, min(9000, left * 0.03)))


@dataclass
class Audio:
    path: Path
    titles: set[str]
    artists: set[str]
    url: str
    duration: int


@dataclass
class ProfileSeed:
    count: int = 0
    track_ids: set[str] = field(default_factory=set)


def scan_audio(roots, selected, db, *, rescan=False):
    by_url, by_id, by_title = (defaultdict(list) for _ in range(3))
    seeds = defaultdict(lambda: defaultdict(ProfileSeed))
    counts, errors = Counter(), []
    unreadable_tags = cache_hits = 0
    for root, path, metadata, size, reused in iter_audio(roots, db, errors, rescan=rescan):
        if size is None:
            errors.append(f"Could not read file: {path}")
        if not size:
            continue
        cache_hits += reused
        counts[str(root)] += 1
        unreadable_tags += bool(metadata["error"] or not metadata["duration_ms"])
        tagged_artists = [*metadata["artists"], *metadata["albumartists"]]
        raw_urls = metadata["urls"]
        url = next((url for raw in raw_urls if (url := soundcloud_url(raw))), "")
        filename = path.name
        while (extension := Path(filename).suffix.lower()) in LOCAL_EXTENSIONS:
            filename = filename[:-len(extension)]
        suffix = FILE_ID.search(filename)
        has_other_source = not url and any(raw.startswith(("https://", "http://")) for raw in raw_urls)
        track_id = suffix[1] if suffix and not has_other_source else ""
        if url:
            profile = url.rsplit("/", 1)[0]
            for key in {artist_key(artist) for artist in tagged_artists} & selected:
                seed = seeds[key][profile]
                seed.count += 1
                if track_id:
                    seed.track_ids.add(track_id)
        folders = path.relative_to(root).parts[:-1]
        labels = credit_keys(*tagged_artists) | {artist_key(folder) for folder in folders}
        titles = set()
        for title in (filename, *metadata["titles"]):
            version_artists, primary_artists = title_credits(clean_title(title), labels | selected)
            labels |= (version_artists | primary_artists) & selected
            titles |= match_title_forms(title, labels)
        local = Audio(path, titles, labels, url, metadata["duration_ms"])
        if url:
            by_url[url].append(local)
        if track_id:
            by_id[track_id].append(local)
        for title in titles:
            by_title[title].append(local)
    return (by_url, by_id, by_title), seeds, counts, errors, unreadable_tags, cache_hits


def load_history(directory):
    title_path = directory / "download_log.txt"
    id_path = directory / "downloaded_songs.txt"
    missing = [str(path) for path in (title_path, id_path) if not path.is_file()]
    ids = set()
    if id_path.is_file():
        for line in id_path.read_text(encoding="utf-8-sig").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0].casefold() == "soundcloud" and (match := TRACK_ID.fullmatch(fields[1])):
                ids.add(match[1])
    return ids, read_title_history(directory), missing


def local_matches(track, artists, index, in_history):
    by_url, by_id, by_title = index
    forms = match_title_forms(track["title"], artists)
    matches = {audio.path: "SoundCloud URL tag" for audio in by_url.get(track["url"], ())}
    for audio in by_id.get(track["id"], ()):
        if audio.url or in_history or (forms & audio.titles and artists & audio.artists):
            matches.setdefault(audio.path, "SoundCloud ID in filename")
    for form in forms:
        for audio in by_title.get(form, ()):
            if audio.path in matches or not artists & audio.artists:
                continue
            if close_duration(track["duration_ms"], audio.duration):
                matches[audio.path] = "Title, artist and duration"
            else:
                matches[audio.path] = "Possible title and artist match"
    return matches


class LookupError(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class Lookups:
    def __init__(self, db):
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS lookup (key TEXT PRIMARY KEY, time REAL NOT NULL, value TEXT NOT NULL)")

    def get(self, key, seconds):
        row = self.db.execute("SELECT time, value FROM lookup WHERE key = ?", (key,)).fetchone()
        if row and time.time() - row[0] < seconds:
            return json.loads(row[1])
        return None

    def checked_at(self, key):
        row = self.db.execute("SELECT time FROM lookup WHERE key = ?", (key,)).fetchone()
        return row[0] if row else float("-inf")

    def put(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO lookup VALUES (?, ?, ?)", (key, time.time(), json.dumps(value)))


def profile_record(item):
    url = soundcloud_url(item.get("permalink_url") or "", profile=True)
    user_id = str(item.get("id", ""))
    if url and user_id.isdecimal() and item.get("username") and item.get("kind") == "user":
        return {"id": user_id, "url": url, "name": item["username"],
                "verified": bool(item.get("verified")), "tracks": item.get("track_count") or 0}
    return None


def track_record(item):
    url = soundcloud_url(item.get("permalink_url") or "")
    match = TRACK_ID.fullmatch(str(item.get("id", "")))
    if not (url and match and item.get("title")) or item.get("sharing") not in (None, "public"):
        return None
    publisher = item.get("publisher_metadata") or {}
    uploader = item.get("user") or {}
    return {
        "id": match[1], "url": url, "title": item["title"], "uploader": uploader.get("username") or "",
        "credits": item.get("metadata_artist") or publisher.get("artist") or "",
        "duration_ms": item.get("duration") or 0, "isrc": str(publisher.get("isrc") or item.get("isrc") or "").strip(),
        "date": (item.get("release_date") or item.get("created_at") or "")[:10],
    }


class SoundCloudCatalog:
    """Use yt-dlp's public SoundCloud session for metadata and retain fields dropped by flat profiles."""

    def __init__(self, ydl, cache, refresh=False):
        self.ie = SoundcloudUserIE(ydl)
        self.cache = cache
        self.age = 0 if refresh else DAY
        self.stopped = False

    def fetch(self, path, query=None, *, tracks=False):
        if self.stopped:
            raise LookupError("SoundCloud paused after rate limiting", 429)
        url = path if path.startswith("https://") else self.ie._API_V2_BASE + path
        if urlsplit(url).netloc != urlsplit(self.ie._API_V2_BASE).netloc:
            raise LookupError("Unexpected SoundCloud pagination URL")
        options = {"query": query or {}, "headers": self.ie._HEADERS}
        if tracks and (target := getattr(self.ie, "_browser_impersonate_target", None)):
            options["impersonate"] = target
        try:
            self.ie.initialize()
            return self.ie._call_api(url, None, **options)
        except (DownloadError, ExtractorError) as error:
            cause = getattr(error, "cause", None)
            status = getattr(cause, "status", None)
            self.stopped = status == 429
            detail = f"HTTP {status}" if status else "metadata request failed"
            raise LookupError(f"SoundCloud {detail}", status) from None

    def profile(self, url):
        key = f"sc:profile:{url}"
        result = self.cache.get(key, self.age)
        if result is None:
            result = profile_record(self.fetch("resolve", {"url": url}))
            if not result:
                raise LookupError("SoundCloud URL did not resolve to a profile")
            self.cache.put(key, result)
        return result

    def profile_for_track(self, track_id):
        key = f"sc:track-profile:{track_id}"
        result = self.cache.get(key, self.age)
        if result is None:
            info = self.fetch(f"tracks/{track_id}")
            track = track_record(info)
            if not track or track["id"] != track_id:
                raise LookupError("Saved SoundCloud ID did not resolve to a public track")
            result = self.profile(track["url"].rsplit("/", 1)[0])
            self.cache.put(key, result)
        return result

    def search(self, kind, name, limit, convert):
        key = f"sc:search:{kind}:{name}:{limit}"
        result = self.cache.get(key, self.age)
        if result is None:
            page = self.fetch(f"search/{kind}", {"q": name, "limit": limit, "linked_partitioning": 1})
            if not isinstance(page.get("collection"), list):
                raise LookupError("Unexpected SoundCloud search response")
            result = [row for item in page["collection"][:limit] if (row := convert(item))]
            self.cache.put(key, result)
        return result

    def uploads(self, profile):
        key = f"sc:uploads:{profile['id']}"
        result = self.cache.get(key, self.age)
        if result is not None:
            return result, ""
        result, seen = [], set()
        url = f"users/{profile['id']}/tracks"
        query = {"limit": 200, "linked_partitioning": 1, "offset": 0}
        try:
            while url:
                if url in seen:
                    raise LookupError("SoundCloud repeated a pagination URL")
                seen.add(url)
                page = self.fetch(url, query, tracks=True)
                if not isinstance(page.get("collection"), list):
                    raise LookupError("Unexpected SoundCloud upload response")
                result.extend(row for item in page["collection"] if (row := track_record(item)))
                url, query = page.get("next_href"), None
        except LookupError as error:
            return result, str(error)
        if not result and profile["tracks"]:
            return result, "Profile advertises uploads but the public listing returned zero"
        self.cache.put(key, result)
        return result, ""


def select_profile(profiles):
    verified = [profile for profile in profiles if profile["verified"]]
    if len(verified) == 1:
        return verified
    return profiles if len(profiles) == 1 else []


def find_profiles(catalog, key, name, seeds, overrides):
    errors = []
    if overrides:
        profiles = []
        for url in overrides:
            try:
                profiles.append(catalog.profile(url))
            except LookupError as error:
                errors.append(f"{url}: {error}")
        return profiles, "Profile override", [], errors
    tagged = []
    for url, seed in sorted(seeds.items(), key=lambda item: (-item[1].count, item[0]))[:4]:
        try:
            profile = catalog.profile(url)
        except LookupError as error:
            profile = None
            if error.status in {404, 410}:
                for track_id in sorted(seed.track_ids, key=int, reverse=True)[:2]:
                    try:
                        profile = catalog.profile_for_track(track_id)
                        break
                    except LookupError:
                        continue
            if profile is None:
                errors.append(f"{url}: {error}")
                continue
        label = artist_key(profile["name"])
        if label == key or (profile["verified"] and seed.count >= 2 and label in {key + "music", key + "official"}):
            tagged.append(profile)
    tagged = list({profile["id"]: profile for profile in tagged}.values())
    if chosen := select_profile(tagged):
        return chosen, "Local SoundCloud tags", tagged, errors
    try:
        found = catalog.search("users", name, 20, profile_record)
    except LookupError as error:
        return [], "Profile search failed", tagged, [*errors, str(error)]
    exact = [profile for profile in found if profile["tracks"] and key in {
        artist_key(profile["name"]), artist_key(profile["url"].rsplit("/", 1)[1])}]
    exact = list({profile["id"]: profile for profile in [*tagged, *exact]}.values())
    chosen = select_profile(exact) if not errors or tagged else []
    return chosen, "SoundCloud profile search" if chosen else "Review profile", exact or found[:5], errors


def credit_evidence(track, key):
    metadata = credit_keys(track["credits"])
    versions, primary = title_credits(track["title"], metadata | {key})
    if key in versions:
        return "Version credit in title"
    if versions:
        return ""
    if key in metadata:
        return "Release artist metadata"
    return "Artist credit in title" if key in primary else ""


def capture(catalog, artists, seeds, overrides, credit_limit):
    tracks, coverage = {}, []
    for key, aliases in artists.items():
        name = aliases[0]
        profiles, source, options, errors = find_profiles(catalog, key, name, seeds[key], overrides.get(key))
        upload_ids, credit_ids = set(), set()
        for profile in profiles:
            uploads, error = catalog.uploads(profile)
            if error:
                errors.append(f"{profile['url']}: {error}")
            for track in uploads:
                track_id = track["id"]
                upload_ids.add(track_id)
                other_credits = tracks[track_id][1] if track_id in tracks else {}
                tracks[track_id] = (track, {**other_credits, name: "Profile upload"})
        if credit_limit:
            try:
                for track in catalog.search("tracks", name, credit_limit, track_record):
                    evidence = credit_evidence(track, key)
                    if evidence and track["id"] not in upload_ids:
                        credit_ids.add(track["id"])
                        tracks.setdefault(track["id"], (track, {}))[1][name] = evidence
            except LookupError as error:
                errors.append(f"Credit search: {error}")
        coverage.append({
            "artist": name, "aliases": " | ".join(aliases), "profile_source": source,
            "profiles": " | ".join(profile["url"] for profile in profiles),
            "profile_options": " | ".join(f"{p['name']} ({p['url']})" for p in options),
            "profile_uploads": len(upload_ids), "other_credited_uploads": len(credit_ids),
            "credit_search_limit": credit_limit, "notes": " | ".join(errors),
        })
        print(f"{name}: {len(upload_ids)} profile uploads, {len(credit_ids)} other credits"
              f"{' [review coverage]' if not profiles or errors else ''}", flush=True)
    return tracks, coverage


def spotify_credentials(env_file):
    names = ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET")
    values = {}
    if env_file:
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and name.strip() in names:
                values[name.strip()] = value.strip().strip("\"'")
    values.update({name: os.environ[name] for name in names if os.environ.get(name)})
    return (values.get(names[0]) or values.get(names[2]), values.get(names[1]) or values.get(names[3]))


def spotify_result(track, artists, items):
    forms = match_title_forms(track["title"], artists)
    possible = None
    for item in items:
        if not item.get("id") or item.get("is_local"):
            continue
        credits = [a["name"] for a in item.get("artists", ()) if a.get("name")]
        item_artists = credit_keys(*credits)
        name = item.get("name") or ""
        item_forms = match_title_forms(name, item_artists)
        same_title = bool(forms & item_forms)
        version_artists, _ = title_credits(name, item_artists)
        same_artist = bool(artists & (item_artists | version_artists))
        same_isrc = bool(track["isrc"] and track["isrc"].upper() == (item.get("external_ids") or {}).get("isrc", "").upper())
        if same_isrc and not same_title:
            same_title = bool(match_title_forms(track["title"], artists | item_artists) & item_forms)
        if not (same_isrc or (same_title and same_artist)):
            continue
        details = {
            "spotify_url": f"https://open.spotify.com/track/{item['id']}",
            "spotify_title": item.get("name", ""), "spotify_artists": ", ".join(credits),
        }
        if same_title and close_duration(track["duration_ms"], item.get("duration_ms")) and (same_artist or same_isrc):
            status = "spotify_listed"
            if item.get("is_playable") is False or item.get("restrictions"):
                status = "spotify_listed_unavailable"
            reason = "ISRC, title and duration" if same_isrc else "Title, artist and duration"
            return {**details, "status": status, "spotify_evidence": reason}
        reason = "ISRC with conflicting title or duration" if same_isrc else "Title and artist with uncertain duration"
        if possible is None:
            possible = {**details, "status": "spotify_possible", "spotify_evidence": reason}
    return possible


def spotify_cooldown_key(credentials):
    return "spotify:cooldown:" + sha256(credentials[0].encode()).hexdigest()[:16]


class SpotifyCatalog:
    def __init__(self, session, credentials, market):
        self.session = session
        self.credentials = credentials
        self.market = market
        self.token = ""
        self.expires = 0
        self.next_request = 0
        self.interval = 0.20

    def request(self, method, url, operation, **kwargs):
        for attempt in range(2):
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.interval
            try:
                with self.session.request(method, url, timeout=15, allow_redirects=False, **kwargs) as response:
                    code = response.status_code
                    if code == 200:
                        return response.json()
                    retry = response.headers.get("Retry-After", "")
                    if code == 429:
                        try:
                            payload = response.json()
                        except ValueError:
                            payload = {}
                        error = payload.get("error", {}) if isinstance(payload, dict) else {}
                        if isinstance(payload, dict) and (
                            payload.get("reason") == "QUOTA_EXCEEDED"
                            or isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED"
                        ):
                            delay = int(retry) if retry.isdecimal() else DAY
                            raise LookupError("Spotify quota exceeded (HTTP 429)", 429, delay)
            except (RequestException, ValueError):
                code, retry = None, ""
            delay = int(retry) if retry.isdecimal() else (60 if code == 429 else 2)
            if attempt == 0 and (code in (None, 502, 503, 504) or code == 429 and delay <= 20):
                if code == 429:
                    self.interval = min(1, self.interval * 1.5)
                self.next_request = max(self.next_request, time.monotonic() + delay)
                continue
            message = f"HTTP {code}" if code else "request failed"
            raise LookupError(f"Spotify {operation} {message}", code, delay)

    def get_catalog(self, path, operation, params):
        if time.monotonic() >= self.expires:
            data = self.request("POST", "https://accounts.spotify.com/api/token", "token", auth=self.credentials,
                                data={"grant_type": "client_credentials"})
            if not data.get("access_token"):
                raise LookupError("Spotify token response did not contain an access token", 401)
            self.token = data["access_token"]
            self.expires = time.monotonic() + data.get("expires_in", 3600) - 30
        return self.request("GET", f"https://api.spotify.com/v1/{path}", operation,
                            params={**params, "market": self.market}, headers={"Authorization": f"Bearer {self.token}"})

    def search(self, query):
        data = self.get_catalog("search", "search", {"q": query, "type": "track", "limit": 10})
        items = (data.get("tracks") or {}).get("items")
        if not isinstance(items, list):
            raise LookupError("Unexpected Spotify search response")
        return items

    def check(self, track, artists, name):
        _, title = title_forms(track["title"], artists)
        isrc = track["isrc"].upper()
        search_title = text_key(title)
        queries = [f"isrc:{isrc}"] if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", isrc) else []
        if not search_title:
            return {"status": "spotify_possible", "spotify_evidence": "Title could not be searched"}
        versions, _ = title_credits(title, artists)
        artist_filter = "" if versions & artists else f" artist:{text_key(name)}"
        queries.append(f"track:{search_title}{artist_filter}")
        if artist_filter and len(credit_keys(track["credits"])) > 1:
            queries.append(f"{search_title} {text_key(name)}")
        possible = None
        for query in dict.fromkeys(queries):
            match = spotify_result(track, artists, self.search(query))
            if match and match["status"] in {"spotify_listed", "spotify_listed_unavailable"}:
                return match
            possible = possible or match
        return possible or {"status": "spotify_no_match", "spotify_evidence": "No matching version in search results"}


def upload_exclusion(track, max_duration):
    duration = track["duration_ms"]
    if 0 < duration <= SHORT_UPLOAD_MS:
        return "Duration is 30 seconds or less"
    if duration > max_duration * 1000:
        return f"Duration exceeds {max_duration} seconds"
    if PREVIEW.search(track["title"]):
        return "Title indicates a preview, teaser, snippet, or set cut"
    return ""


def build_rows(tracks, coverage, audio, history, max_duration, dismissed_ids=frozenset()):
    index, roots_ok = audio
    ids, titles, missing = history
    resolved = {item["artist"] for item in coverage if item["profiles"]}
    rows = []
    for track, credits in tracks.values():
        artists = credit_keys(track["uploader"], track["credits"], *credits)
        id_hit = track["id"] in ids
        title_hit = legacy_id(track) in titles
        local = local_matches(track, artists, index, id_hit)
        exclusion_reason = upload_exclusion(track, max_duration)
        if exclusion_reason:
            status = "preview_or_long_upload"
        elif any(reason in {"SoundCloud URL tag", "SoundCloud ID in filename"} for reason in local.values()):
            status = "local_soundcloud_match"
        elif "Title, artist and duration" in local.values():
            status = "local_likely_match"
        elif local:
            status = "local_possible_match"
        elif id_hit or title_hit:
            status = "history_only"
        elif not roots_ok or missing:
            status = "local_coverage_incomplete"
        elif not any(reason == "Profile upload" or (reason == "Release artist metadata" and name in resolved)
                     for name, reason in credits.items()):
            status = "review_artist_credit"
        else:
            status = "spotify_unchecked"
        dismissed = track["id"] in dismissed_ids
        if dismissed and status == "spotify_unchecked":
            status = "dismissed"
        name = min(credits, key=lambda name: credits[name] != "Profile upload")
        rows.append({**track, "status": status, "artist": name,
                     "dismissed": dismissed,
                     "exclusion_reason": exclusion_reason,
                     "artist_evidence": " | ".join(f"{name}: {reason}" for name, reason in credits.items()),
                     "id_history": id_hit, "title_history": title_hit,
                     "local_evidence": " | ".join(f"{path} ({reason})" for path, reason in sorted(local.items())),
                     "spotify_evidence": HISTORY_ONLY_SPOTIFY_EVIDENCE if status == "history_only" else "",
                     "artist_keys": artists})
    return sorted(rows, key=lambda row: (row["date"], int(row["id"])), reverse=True)


def spotify_track_lookup_key(row, market):
    identity = [row[k] for k in ("id", "title", "uploader", "credits", "duration_ms", "isrc", "artist")]
    version = "v4" if clean_title(row["title"]) != unicodedata.normalize("NFKC", row["title"]).strip() else "v3"
    return f"sp:{version}:{market}:{json.dumps(identity)}"


def check_spotify(rows, spotify, cache, limit, *, metrics, refresh=False, cache_days=7, cooldown_cache=None):
    eligible = [row for row in rows if row["status"] == "spotify_unchecked"]
    if not spotify:
        return "Spotify credentials were not supplied or Spotify was skipped"
    checked = reused = 0
    cooldown_cache = cache if cooldown_cache is None else cooldown_cache
    cooldown_key = spotify_cooldown_key(spotify.credentials)
    blocked = cooldown_cache.get(cooldown_key, 365 * DAY) or 0
    problem = "Spotify rate limit is still active" if blocked > time.time() else ""
    print(f"Checking Spotify ({spotify.market}) for {len(eligible)} tracks with no local or history match.", flush=True)
    if limit is not None and not problem:
        eligible.sort(key=lambda row: cache.checked_at(spotify_track_lookup_key(row, spotify.market)))
    for row in eligible:
        row["spotify_market"] = spotify.market
        key = spotify_track_lookup_key(row, spotify.market)
        saved = None if refresh else cache.get(key, cache_days * DAY)
        if saved is not None:
            reused += 1
            row.update(saved)
            continue
        if problem or (limit is not None and checked >= limit):
            continue
        try:
            result = spotify.check(row, row["artist_keys"], row["artist"])
        except LookupError as error:
            row.update(status="spotify_error", spotify_evidence=str(error))
            if error.status == 429:
                cooldown_cache.put(cooldown_key, time.time() + max(1, error.retry_after or 60))
            problem = str(error)
            continue
        checked += 1
        result["spotify_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cache.put(key, result)
        row.update(result)
        if checked % 100 == 0:
            print(f"Spotify checked {checked} new tracks.", flush=True)
    metrics.update(new_spotify_checks=checked, cached_spotify_checks=reused, spotify_error=problem)
    return problem or ("Spotify lookup limit reached" if any(row["status"] == "spotify_unchecked" for row in eligible) else "")


def read_profiles(path):
    if not path:
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Profile overrides must be a JSON object mapping artist names to SoundCloud profile URLs")
    profiles = defaultdict(list)
    for name, values in data.items():
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list) or not values:
            raise ValueError(f"Specify at least one SoundCloud profile URL for {name}")
        for value in values:
            url = soundcloud_url(value, profile=True) if isinstance(value, str) else ""
            if not url:
                raise ValueError(f"Invalid SoundCloud profile URL for {name}")
            profiles[artist_key(name)].append(url)
    return {key: list(dict.fromkeys(urls)) for key, urls in profiles.items()}


def report_csv(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            cells = {}
            for key in fields:
                value = row.get(key, "")
                if isinstance(value, str) and value and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                cells[key] = value
            writer.writerow(cells)


def read_dismissed_tracks(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return set()
    ids = set()
    for number, line in enumerate(lines, 1):
        key = line.partition("#")[0].strip()
        if not key:
            continue
        match = TRACK_ID.fullmatch(key)
        if not match:
            raise ValueError(f"{path}:{number}: expected a SoundCloud track ID or dismiss_key")
        ids.add(match[1])
    return ids


def write_reports(directory, rows, coverage, summary):
    fields = ("artist", "title", "status", "url", "date", "uploader", "credits", "duration_ms", "id", "isrc",
              "artist_evidence", "id_history", "title_history", "local_evidence", "spotify_url", "spotify_title",
              "spotify_artists", "spotify_evidence", "spotify_market", "spotify_checked_at", "exclusion_reason",
              "dismiss_key", "dismissed")
    for row in rows:
        row["dismiss_key"] = f"soundcloud:tracks:{row['id']}"
    handled = {"local_soundcloud_match", "local_likely_match", "spotify_listed", "spotify_listed_unavailable",
               "preview_or_long_upload"}
    report_csv(directory / "all_tracks.csv", rows, fields)
    report_csv(directory / "on_spotify.csv", (row for row in rows if row["status"] == "spotify_listed"), fields)
    candidates = [row for row in rows if row["status"] == "spotify_no_match" and not row.get("dismissed")]
    report_csv(directory / "candidates.csv", candidates, fields)
    report_csv(directory / "history_missing_local.csv", (row for row in rows if row["status"] == "history_only"), fields)
    report_csv(directory / "previews_and_long_uploads.csv",
               (row for row in rows if row["status"] == "preview_or_long_upload"), fields)
    report_csv(directory / "review.csv",
               (row for row in rows if not row.get("dismissed") and row["status"] not in handled | {"spotify_no_match"}), fields)
    report_csv(directory / "artists.csv", coverage, ("artist", "aliases", "profile_source", "profiles", "profile_options",
                                                      "profile_uploads", "other_credited_uploads", "credit_search_limit", "notes"))
    summary["statuses"] = dict(Counter(row["status"] for row in rows))
    summary.update(candidate_count=len(candidates), dismissed_tracks=sum(bool(row.get("dismissed")) for row in rows))
    (directory / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--artist-file", type=Path, default=Path("artist_list.txt"), help="one artist per line (default ./artist_list.txt)")
    cli.add_argument("--artist", action="append", help="audit only this artist from the list (repeatable)")
    cli.add_argument("--profiles", type=Path, help="JSON mapping of artists to known SoundCloud profile URLs")
    add_library_arguments(cli)
    history = cli.add_mutually_exclusive_group()
    history.add_argument("--history-dir", type=Path, help="both history files (defaults to --offline-dir or ./downloads)")
    history.add_argument("--no-history", action="store_true", help="search without checking download history")
    cli.add_argument("--report-dir", type=Path, default=ROOT / ".artist-release-audit")
    cli.add_argument("--dismissals", type=Path, help="SoundCloud track IDs to hide from candidates and review")
    cli.add_argument("--credit-limit", type=int, default=30, help="SoundCloud search results per artist (0 disables; max 200)")
    cli.add_argument("--max-duration", type=positive_int, default=1200,
                     help="send longer uploads to previews_and_long_uploads.csv (seconds)")
    cli.add_argument("--refresh-soundcloud", action="store_true", help="refresh public metadata even if cached today")
    cli.add_argument("--spotify-env", type=Path, help="load Spotify client credentials from this existing .env file")
    cli.add_argument("--rescan", action="store_true", help="reread local audio metadata")
    cli.add_argument("--spotify-cache-days", type=positive_int, default=7,
                     help="maximum age of reusable Spotify evidence (default 7 days)")
    cli.add_argument("--refresh-spotify", action="store_true", help="refresh Spotify evidence without reusing saved checks")
    cli.add_argument("--skip-spotify", action="store_true", help="write local and SoundCloud evidence without Spotify lookups")
    cli.add_argument("--market", default="US", type=str.upper, help="Spotify country code (default US)")
    cli.add_argument("--spotify-limit", type=positive_int, help="limit new Spotify track checks on this run; later runs reuse results")
    args = cli.parse_args(argv)
    if not 0 <= args.credit_limit <= 200 or not re.fullmatch(r"[A-Z]{2}", args.market):
        cli.error("Use --credit-limit between 0 and 200 and a two-letter --market")
    artists = defaultdict(list)
    try:
        for name in args.artist_file.expanduser().read_text(encoding="utf-8-sig").splitlines():
            name = name.lstrip("\ufeff").strip()
            if name and not name.startswith("#") and (key := artist_key(name)) and name not in artists[key]:
                artists[key].append(name)
        overrides = read_profiles(args.profiles.expanduser() if args.profiles else None)
        credentials = spotify_credentials(args.spotify_env.expanduser() if args.spotify_env else None) if not args.skip_spotify else ()
    except (OSError, ValueError) as error:
        cli.error(str(error))
    if args.artist:
        wanted = {artist_key(name) for name in args.artist}
        if wanted - artists.keys():
            cli.error("Every --artist must appear in the artist list")
        artists = {key: names for key, names in artists.items() if key in wanted}
    if not artists:
        cli.error("The artist list is empty")
    if not args.skip_spotify and not all(credentials):
        cli.error("Supply Spotify client credentials or use --skip-spotify")
    roots = library_roots(args.music_dir, args.offline_dir)
    history_dir = None if args.no_history else (args.history_dir or args.offline_dir or OUTPUT_DIR).expanduser().resolve()
    try:
        history = load_history(history_dir) if history_dir is not None else (set(), set(), [])
    except (OSError, ValueError) as error:
        cli.error(str(error))
    base = args.report_dir.expanduser().resolve()
    try:
        dismissed_ids = read_dismissed_tracks((args.dismissals or base / "soundcloud-dismissals.txt").expanduser())
    except (OSError, ValueError) as error:
        cli.error(str(error))
    directory = create_report_directory(base, "missed-soundcloud")
    started = time.monotonic()
    print(f"Scanning {len(roots)} music folder(s) for {len(artists)} artists.", flush=True)
    with closing(open_metadata_cache(base, ROOT)) as metadata_db:
        index, seeds, counts, scan_errors, unreadable_tags, cache_hits = scan_audio(
            roots, set(artists), metadata_db, rescan=args.rescan)
    scan_seconds = round(time.monotonic() - started, 2)
    print(f"Indexed {sum(counts.values())} audio files in {scan_seconds}s ({cache_hits} cached metadata reads). "
          f"Download histories contain {len(history[0])} SoundCloud IDs and {len(history[1])} title keys.", flush=True)
    summary = {"audio_roots": {str(root): counts[str(root)] for root in roots}, "scan_errors": scan_errors,
               "unreadable_audio_metadata": unreadable_tags, "history_dir": str(history_dir) if history_dir is not None else None,
               "soundcloud_history_ids": len(history[0]), "title_history_keys": len(history[1]),
               "missing_history_files": history[2], "spotify_market": args.market, "artists": len(artists),
               "cached_metadata_files": cache_hits, "scan_seconds": scan_seconds,
               "new_spotify_checks": 0, "cached_spotify_checks": 0}
    options = {"quiet": True, "no_warnings": True, "cachedir": False, "socket_timeout": 15, "retries": 1,
               "extractor_retries": 0, "simulate": True}
    with closing(sqlite3.connect(base / "lookups.sqlite3", timeout=30)) as db, YoutubeDL(options) as ydl, Session() as session:
        cache = Lookups(db)
        catalog = SoundCloudCatalog(ydl, cache, args.refresh_soundcloud)
        spotify = SpotifyCatalog(session, credentials, args.market) if credentials and all(credentials) else None
        tracks, coverage = capture(catalog, artists, seeds, overrides, args.credit_limit)
        rows = build_rows(tracks, coverage, (index, not scan_errors), history, args.max_duration, dismissed_ids)
        try:
            with closing(open_metadata_cache(base, ROOT)) as shared_db:
                summary["spotify_notes"] = check_spotify(
                    rows, spotify, cache, args.spotify_limit, metrics=summary, refresh=args.refresh_spotify,
                    cache_days=args.spotify_cache_days, cooldown_cache=Lookups(shared_db))
        except KeyboardInterrupt:
            summary["audit_outcome"] = "partial"
            summary["spotify_notes"] = "Spotify lookup interrupted. Completed checks were saved."
            write_reports(directory, rows, coverage, summary)
            print(f"Partial reports: {directory}", flush=True)
            return 130
    summary["soundcloud_coverage_gaps"] = sum(not entry["profiles"] or bool(entry.get("notes")) for entry in coverage)
    summary["audit_outcome"] = "partial" if (
        summary["scan_errors"] or summary["missing_history_files"] or summary["soundcloud_coverage_gaps"]
        or summary.get("spotify_error") or (spotify and summary["spotify_notes"])
    ) else "completed"
    summary["elapsed_seconds"] = round(time.monotonic() - started, 2)
    write_reports(directory, rows, coverage, summary)
    print(f"{len(rows)} SoundCloud uploads, {summary['candidate_count']} candidates. Reports: {directory}", flush=True)
    if summary["spotify_notes"] and spotify:
        print(summary["spotify_notes"], flush=True)
    return int(bool(summary["scan_errors"] or summary.get("spotify_error")
                    or summary["soundcloud_coverage_gaps"] or summary["missing_history_files"]))


if __name__ == "__main__":
    raise SystemExit(main())
