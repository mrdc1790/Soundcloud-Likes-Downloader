"""Read and cache the local audio evidence used by both release audits."""

from contextlib import closing
import json
import os
from pathlib import Path
from shutil import which
import sqlite3
import subprocess

from mutagen import File, MutagenError
from mutagen.mp3 import MP3

LOCAL_EXTENSIONS = (".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg",
                    ".aif", ".aiff", ".opus", ".wma", ".alac")


def tag_values(tags, *names):
    for name in names:
        for key in tags:
            if key == name or (isinstance(key, str) and key.startswith(f"{name}:")):
                value = tags[key]
                values = getattr(value, "text", getattr(value, "url", value))
                for value in values if isinstance(values, (list, tuple)) else [values]:
                    if isinstance(value, bytes):
                        value = value.decode("utf-8", errors="replace")
                    if isinstance(value, str) and value.strip():
                        yield value.strip()


def audio_metadata(path):
    try:
        if not path.stat().st_size:
            raise ValueError("File is empty (0 bytes)")
        try:
            audio = MP3(path) if path.suffix.lower() == ".mp3" else File(path)
        except MutagenError:
            audio = File(path)
        if audio is None:
            raise ValueError("Unrecognized audio")
        tags = audio.tags or {}
        duration = getattr(audio.info, "length", 0) or 0
        duration_error = ""
        if not duration and (probe := which("ffprobe")):
            try:
                result = subprocess.run([probe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                                         "stream=duration:format=duration", "-of", "json", str(path)],
                                        capture_output=True, text=True, timeout=15, check=True)
                data = json.loads(result.stdout)
                if data.get("streams"):
                    stream = data["streams"][0].get("duration")
                    value = stream if stream not in (None, "N/A") else data.get("format", {}).get("duration")
                    duration = float(value) if value not in (None, "N/A") else 0
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                duration_error = f"FFprobe could not read the duration ({type(error).__name__})"
        return {
            "titles": list(tag_values(tags, "TIT2", "title", "©nam", "Title")),
            "artists": list(tag_values(tags, "TPE1", "artist", "©ART", "Author")),
            "albumartists": list(tag_values(tags, "TPE2", "albumartist", "aART", "WM/AlbumArtist")),
            "isrcs": list(tag_values(tags, "TSRC", "isrc", "ISRC", "----:com.apple.iTunes:ISRC", "WM/ISRC")),
            "urls": list(tag_values(tags, "TXXX:purl", "purl", "----:com.apple.iTunes:purl", "WOAS",
                                    "WOAF", "WXXX", "TXXX:comment", "COMM", "comment", "©cmt")),
            "duration_ms": round(duration * 1000), "error": duration_error,
        }
    except (OSError, ValueError, MutagenError) as error:
        reason = str(error) if isinstance(error, (ValueError, MutagenError)) else type(error).__name__
        return {"titles": [], "artists": [], "albumartists": [], "isrcs": [], "urls": [],
                "duration_ms": 0, "error": f"Could not read audio metadata: {reason}"}


def iter_audio(roots, db, errors, *, rescan=False, reader=None):
    db.execute("CREATE TABLE IF NOT EXISTS audio_metadata "
               "(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, metadata TEXT)")
    reader = reader or audio_metadata
    seen = set()
    count = 0
    for root in dict.fromkeys(roots):
        if not root.is_dir():
            errors.append(f"Folder unavailable: {root}")
            continue
        for directory, _, names in os.walk(root, onerror=lambda error: errors.append(str(error))):
            for name in sorted(names):
                if os.path.splitext(name)[1].lower() not in LOCAL_EXTENSIONS:
                    continue
                path = Path(directory, name)
                key = os.path.normcase(str(path))
                if key in seen:
                    continue
                seen.add(key)
                reused, size = False, None
                try:
                    before = path.stat()
                    size = before.st_size
                    cached = None if rescan else db.execute(
                        "SELECT metadata FROM audio_metadata WHERE path=? AND size=? AND mtime_ns=?",
                        (key, before.st_size, before.st_mtime_ns)).fetchone()
                    metadata = json.loads(cached[0]) if cached else None
                    reused = (metadata is not None and "urls" in metadata and
                              (bool(metadata["duration_ms"]) or metadata["error"].startswith("Could not read audio metadata:")))
                    if not reused:
                        metadata = reader(path)
                        after = path.stat()
                        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                            metadata["error"] = "File changed during scan. Rerun after the writer finishes."
                        else:
                            db.execute("INSERT OR REPLACE INTO audio_metadata VALUES (?, ?, ?, ?)",
                                       (key, before.st_size, before.st_mtime_ns, json.dumps(metadata)))
                except OSError:
                    size = None
                    metadata = {"titles": [], "artists": [], "albumartists": [], "isrcs": [], "urls": [],
                                "duration_ms": 0, "error": "Could not read file"}
                count += 1
                if count % 500 == 0:
                    db.commit()
                yield root, path, metadata, size, reused
    db.commit()


def open_metadata_cache(base, repo_root):
    cache_path = base / "local-spotify-lookups.sqlite3"
    legacy = repo_root / ".local-spotify-audit" / "lookups.sqlite3"
    if base == (repo_root / ".artist-release-audit").resolve() and not cache_path.exists() and legacy.is_file():
        with closing(sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(cache_path, timeout=30)) as target:
            source.backup(target)
    return sqlite3.connect(cache_path, timeout=30)
