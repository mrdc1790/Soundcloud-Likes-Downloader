# Contributor guidance

## Shared GitHub Project tracking

For work performed for repository owner `mrdc1790`, use the existing
[Personal Development Project](https://github.com/users/mrdc1790/projects/1)
when tracking adds value. This is a private planning workspace; outside
contributors are not expected to have access.

- Track substantial features, bugs, work spanning repositories, multi-session
  work, and meaningful blockers or follow-ups. Skip typo fixes, tiny cleanups,
  and routine questions unless the owner asks to track them. Do not import an
  entire backlog or create tasks just because an older repository exists.
- At the start of worthwhile work, check the Project and relevant repository
  issues for an existing item. Reuse it instead of creating duplicates. If
  needed, add the repository issue or pull request, or create a private draft
  with the repository name and a concrete outcome.
- Maintain Status (Todo, In Progress, Done), Area (Music, Health, Website,
  Other), and Priority (High, Medium, Low) when supported by the task. Do not
  invent priorities, deadlines, requirements, or completion claims.
- Update the item when work starts, materially changes, becomes blocked, or
  finishes. Describe blockers in the item body; use the available Status
  options. Mark Done only after the intended outcome and relevant checks are
  complete, and link the commit, pull request, or other verification.
- Keep detailed implementation plans in repository documentation and link
  them from the item. Preserve separate repository ownership and runtime
  boundaries. Never copy credentials, personal data, or private chat contents
  into issues or Project items; public issues and pull requests remain public
  even when tracked in a private Project.
- Use available GitHub tools, or the authenticated `gh project` CLI when the
  connector does not support Projects. If access is unavailable, continue the
  authorized repository work and report the pending tracking update. Do not
  claim synchronization succeeded, create another Project, change visibility,
  or broaden credentials without the owner's authorization.
- In the final work summary, briefly state the Project update, or explain why
  tracking was unnecessary or unavailable. These instructions guide agents
  during work; they do not create a background synchronization service.

## Layout and checks

- `soundcloud_downloader.py` is the CLI entry point. `downloader_cli.py` and `soundcloud_quality.py` handle shared workflow and format selection. See `DESKTOP_GUI.md` for the desktop app.
- Install dependencies with `python -m pip install -r requirements.txt`. Run `python -m unittest discover -s tests -v` from the root. Linux CI runs it under `xvfb-run -a` with FFmpeg installed.
- Keep live browser cookies and download history out of fixtures. Use mocked downloader inputs when checking workflow behavior.
