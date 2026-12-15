# Schedule downloads and audits

Use your operating system's scheduler to run the existing commands. First run each intended command manually from the repository with the same Python interpreter, folders, and credentials the scheduled job will use. Set the job's working directory to the repository or supply absolute paths to the script, inputs, and report root.

1. If you want a download step, configure a likes URL and authentication using the [CLI setup](../README.md#everyday-commands). Use an explicit completion limit, for example `python soundcloud_downloader.py likes --limit 25 -o downloads`.
2. Schedule the [local Spotify audit](LOCAL_SPOTIFY_AUDIT.md) to find files you already have on Spotify. Use `--spotify-limit` to manage the number of new recording checks per run.
3. Schedule the [missed-release audit](MISSED_SOUNDCLOUD_RELEASES.md) to check artist catalogs for new leads. Point it at the actual downloader history folder if that differs from your staging folder.

Run these steps in order when they share a library. On Windows, use Task Scheduler with the intended user's account and configure the job to skip overlapping launches. On macOS or Linux, a `launchd` job, cron entry, or systemd timer can run the same commands. Save stdout and stderr locally and check the generated summaries for missing paths, provider errors, and pending checks. A successful exit can still contain unchecked rows. Preserve the lookup database between runs so rate-limit cooldowns and completed checks can be reused.

For backups or a searchable index, back up the audio, the two downloader histories, and audit outputs according to what you need to recover. Reports are dated evidence snapshots. If indexing or hosting results later, keep source coverage and status with each row and store credentials separately. See [audit evidence and caches](AUDIT_EVIDENCE.md).
