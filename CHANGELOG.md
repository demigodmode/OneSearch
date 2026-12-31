# Changelog

All notable changes to OneSearch will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Incremental scans of local sources retry failed files. If Meilisearch rejects a batch during a full reindex, those files can now return to search on the next scan without a manual full reindex. (#363)

## [1.9.0] - 2026-12-06

The big change is under the hood: OneSearch now ships with Meilisearch v1.59 instead of v1.12. Upgrading is still just pulling the new image. On the first start your existing index is converted in place, and if that fails, OneSearch rebuilds it from your sources by itself. Future Meilisearch updates can convert the index in place too, so they won't need a full reindex.

Going back to 1.8.x after upgrading means deleting the index volume and reindexing. See the [1.9.0 upgrade notes](https://onesearch.readthedocs.io/en/latest/getting-started/upgrading/#upgrading-to-190).

### Changed

- The bundled search engine is now Meilisearch v1.59 (was v1.12). Two years of engine updates come with it:
  - From now on, Meilisearch updates convert the existing index in place. Before, a new engine version meant a dump or a full reindex.
  - Several memory leaks during indexing are fixed, and indexing uses less memory overall. Meilisearch also respects the container's memory limit now, which helps on small machines like a Raspberry Pi.
  - The index wastes less disk space over time, thanks to better compaction.
  - Search is a bit better: typo tolerance fixes, more accurate ranking scores, better German word splitting, and fixes for a few search crashes.
  - The image is larger because of the new binary.
- Indexing is faster. In our tests, 200,000 small files on a Raspberry Pi 5 took about 400 s, down from 500 s on 1.8.1.
- Reindex and Full reindex on the Sources page start in the background now. The dialog closes right away, and the Status page shows the source as indexing until it's done. `onesearch source reindex` says the reindex started instead of waiting for it. (#348)
- Automatic indexing limits were re-measured on the new Meilisearch. A container with about 3.6 GB now gets 3 indexing threads instead of 4.
- For agent sources, the Status page no longer offers Clean for failed files. It says to run a full reindex instead, since cleanup runs on the agent.

### Added

- OneSearch rebuilds the search index by itself when it finds it empty but your sources were indexed before, for example after a lost index volume. Everyone sees a banner until it's done. `INDEX_AUTO_REBUILD=false` turns that off, and admins then get a Status page note asking for a full reindex. Sources on an offline agent wait for their agent, and admins see which ones on the Status page.

### Deprecated

- Legacy mode (`docker-compose.legacy.yml`, Meilisearch in its own container) is deprecated and will be removed in a future version. It still works, including with Meilisearch v1.12. Admins see a note on the Status page and a warning in the logs. The legacy compose file now uses Meilisearch v1.59 with in-place conversion, if you choose to replace yours.

### Fixed

- Full reindex on a big local source kept the dialog spinning and then showed "Could not start the full reindex" after a minute, even though the reindex was still running. (#348) Reindexing now carries on in the background, and if it fails, the Status page says why on that source until the next reindex works. Scheduled scans and the automatic index rebuild report failures there too.
- Files only count as indexed once Meilisearch confirms it took them. Before, a batch the engine rejected still showed as indexed, and the next scan skipped those files.
- One unreadable file on an agent source could stop the agent. It now shows up as a failed file and the agent keeps running. A text file too large to index is listed as failed too, with a clear message.
- Files that failed on their first scan of an agent source didn't show up in the Status page's failed list.
- Deleting a source while it's being indexed is refused with a message to try again when it's done. Before, the delete could race the reindex and leave some of the source's files in search.
- `onesearch status <source>` shows when a reindex is running and why the last one failed.
- A Meilisearch master key shorter than 16 characters now stops OneSearch at startup with a clear message, instead of Meilisearch failing to start.

### Upgrade notes

- After upgrading, older versions can't read the converted index and won't start on it. Going back to 1.8.x means deleting the index volume and running a full reindex on each source. The [upgrade notes](https://onesearch.readthedocs.io/en/latest/getting-started/upgrading/#upgrading-to-190) have the commands.

---

## [1.8.1] - 2026-11-27

### Fixed

- Searching for a document's tags, keywords, subject or author found nothing unless the same words were in its text, name or path. This covers `tags` and `author` in Markdown front matter, keywords, subject and author in Office files, and subject and author in PDFs. Files that are already indexed pick this up on their next full reindex. A normal reindex skips unchanged files, so it won't.

---

## [1.8.0] - 2026-11-08

OneSearch isn't single-user anymore. You can add more people as admins or members, everyone gets their own sign-in and API tokens, and admins get an audit log of who did what.

If `SESSION_SECRET` is set, upgrading from 1.7.x needs no extra steps. If it isn't, OneSearch now generates a key and saves it in the data folder, which signs everyone out once after the upgrade. You can set your own instead: generate one with `openssl rand -base64 32` and add `SESSION_SECRET=<that key>` to your `.env` ([details](https://onesearch.readthedocs.io/en/latest/configuration/environment-variables/#authentication)). See also the [1.8.0 upgrade notes](https://onesearch.readthedocs.io/en/latest/getting-started/upgrading/#upgrading-to-180).

### Added

- User accounts, each one an admin or a member. Admins add users on **Admin > Users** with a temporary password, and the new user picks their own password at first sign-in. Admins can change roles, disable and re-enable accounts, reset passwords and delete users. Nobody can disable, demote or delete their own account, and the last active admin can't be removed.
- Members can search, open, preview and download documents. They don't see Sources, Status, Agents, Settings, Users or Audit log.
- An Account page for every user, with password change and API tokens.
- API tokens for scripts and other apps. They start with `os_`, can expire after 30 days, 90 days, a year, or never, and can only search and open documents. `onesearch login --token` and `ONESEARCH_TOKEN` accept them for `onesearch search`. Admins can see and revoke any user's tokens.
- An audit log for admins under **Admin > Audit log**. It records sign-ins and failed sign-ins, user and token changes, source and agent changes, and settings changes. Entries are kept for 90 days by default. The number of days is set under **Settings > Audit log**.
- `onesearch-admin reset-password` for when you're locked out. Run it with `docker exec`. It prints a temporary password and ends the user's sessions.

### Changed

- Upgrading from 1.7.x needs no steps if you set `SESSION_SECRET`. The existing account becomes an admin. Sessions from before the upgrade keep working until they expire. Installs without `SESSION_SECRET` are signed out once.
- Sessions and download links end right away when a user's role or status changes or an admin resets their password. Changing your own password ends your other sessions.
- The gear icon in the header now opens Account for everyone. Admins see the admin pages listed under it, and members get a Settings page with the Appearance and Search options, saved in their browser.
- Long text pages have Previous/Next under the text as well as above it.
- The Metadata card on a file's page starts collapsed.

### Fixed

- Code files that start with a docstring got the docstring as their title, quotes included. Quote and comment markers are now stripped. Existing files pick up the new title on their next full reindex.
- `/api/health`, and the rest of the API with it, could hang forever when Meilisearch stopped answering. Meilisearch calls now time out, and the health check no longer blocks other requests.
- A file that changed and then failed to index kept showing up for its old text. Its old index entry is now removed.
- Photo metadata was missing aperture, exposure, focal length, ISO and lens for most camera photos, because those are stored in a part of the EXIF data that wasn't read. GPS from real photo files was broken for the same reason.
- Search snippets could end in a broken highlight tag.
- Document pages didn't always show the file extension, PDFs included.
- Markdown task list checkboxes had no name for screen readers, and ticked ones were hard to read.
- `onesearch ... --json` could print invalid JSON when piped, because long lines got wrapped.
- Clear filters on the search page came back after a reload.
- Reindex, full reindex and delete on the Sources page failed silently. They now show the error.
- Status didn't show "Next scan" for sources on an interval or the global default schedule.
- On a phone, the header buttons had no name for screen readers, and search results couldn't be opened from the keyboard.

### Security

- Sign-in rate limiting could be bypassed by sending a made-up `X-Forwarded-For` header. The client address now comes from the bundled proxy only, and anything sent by other clients is ignored.
- The fallback signing key was a fixed string in the source, so anyone could forge a session, admin included. Without `SESSION_SECRET`, a random key is now generated and saved in the data folder.
- For up to 60 seconds, a download link (the short-lived link behind the Download button) also worked as a normal sign-in. Sign-in now only accepts tokens issued for signing in, and anything else is rejected with a 401. This has been possible since download links were added.

---

## [1.7.1] - 2026-10-25

### Breaking changes

Source and pip installations now require Python 3.11 or newer. (#323)

#### Who is affected

Users and developers running the server, CLI or agent on Python 3.10 must upgrade Python before updating OneSearch. Existing installations keep working. The new minimum applies when upgrading.

#### Who is not affected by this requirement

- Docker users: the images include Python 3.13, so no host Python upgrade is needed.
- Packaged native agent users: the agent bundles its own runtime.
- Source and pip users already on Python 3.11 or newer.

#### Why we changed it

Pillow 13 requires Python 3.11+, which sets the new minimum for the patched dependencies. Docker and native builds remain on Python 3.13.

### Security

- Updated Pillow to 13.0.0, pypdf to 6.21.2 and certifi to 2026.10.23. (#323)
- Added direct agent dependency floors for standalone upgrades, including when an older backend is already installed. The CLI also requires patched certifi. (#323)
- Updated the frontend development dependency undici from 8.11.2 to 8.12.3. (#321)

### Maintenance

- Added Python 3.11/3.12/3.13 CI coverage for the backend, CLI, shared contracts and Linux agent. Windows agent checks use 3.13. CI uses `--frozen` installs. (#323)
- Tests now verify PDF text extraction and decoded image previews. Office fixtures include images, and agent metadata tests check dependency minimums. (#323)
- Updated frontend dependencies, including React 19.3.1, Radix components and test tooling. (#324)
- Added a README demo video and revised the comparisons and installation instructions. (#319, #320)

---

## [1.7.0] - 2026-10-23

### Added

- Select up to 25 local folders or folders from one approved remote agent as separate sources in **Admin > Sources**. Each folder gets its own name; patterns, schedule, and remote processing mode can be shared. Saved batches show per-folder results and can be resumed after a page reload or lost connection. Retrying a saved batch does not create its successful sources again. (#280)
- A Docker startup smoke check now runs for pull requests and pushes to `main`. Before a Docker image or CLI package is published by the release workflow, the check builds the candidate commit, starts it with disposable data, indexes a file, and confirms search works. Publication uses the same commit that passed the check. This does not gate GitHub release creation or the separate agent release workflow. (#97)

### Fixed

- Remote agent folder browsing skips named pipes instead of waiting for a writer. Regular folders still appear in the picker. (#281)
- The batch dialog refreshes the Sources list when it closes after creation and restores saved results when reopened. Selection, review, and results are separate steps. Results label each folder's status, and the review step's remove icon is visible in both themes. (#280)

---

## [1.6.1] - 2026-10-14

### Fixed

- Meilisearch no longer runs the container out of memory during a big indexing run. The bundled Meilisearch sized itself from the host and ignored the container's memory limit, so in a small container on a large machine it grew until it was killed, restarted, picked the same task up again and was killed again. OneSearch now sets Meilisearch's indexing threads and memory cap at startup from the memory the container actually has, and logs what it picked. `MEILI_MAX_INDEXING_THREADS` and `MEILI_MAX_INDEXING_MEMORY` can be set in `.env` to override it, and `docker-compose.legacy.yml` defaults to 4 threads. Update your compose file to pick up the two variables. (#306)
- The remote agent now says which allowed root is wrong and why when it rejects its config: the path doesn't exist (with a hint to check the Docker mount), isn't a directory, isn't readable, isn't absolute, or the `root_id` is used twice. It used to print one generic sentence for all of these, and `config check` showed a Python traceback. `service install` also says what's actually wrong now, usually that the agent hasn't been enrolled yet, instead of "service credential backend is unavailable". (#309)

---

## [1.6.0] - 2026-10-07

Upgrading from 1.5.0 or earlier takes one manual step: your compose file needs replacing. See [Upgrading from 1.5.0 or earlier](https://onesearch.readthedocs.io/en/latest/getting-started/upgrading/#upgrading-from-150-or-earlier).

### Added

- The Docker image now includes `ffprobe`, built from the official FFmpeg source, so audio and video files get their tags, duration, codecs and dimensions indexed. Before this the image had no `ffprobe` and media files were indexed by filename only. Run a full reindex on sources with media files to pick the metadata up. (#298)
- `ONESEARCH_IMAGE` in `.env` picks which image the compose files run, so you can pin a version or point at your own build without editing the compose file. (#298)
- A `SECURITY.md` with how to report a vulnerability privately through GitHub. The docs used to say to email the maintainers. (#294)

### Changed

- `docker-compose.yml` and `docker-compose.legacy.yml` now pull the published image by default, so the quick start works with just the compose file and `.env`. Before this they tried to build from source, which fails outside a checkout of the repo. (#298)
- Removed `docker-compose.managed-meili.yml`. It was a copy of `docker-compose.yml` left over from before managed Meilisearch became the default. If you still use it, switch to `docker-compose.yml`; the two were identical. (#298)
- Both compose files now pass every backend setting through to the container when you set it in `.env` or the shell. Before this only a handful of variables got through, so settings like `ALLOWED_SOURCE_PATHS`, `SCHEDULE_TIMEZONE` and the size limits did nothing when set in `.env`. If your `.env` has values you set a while ago and forgot about, they take effect after you update your compose file. (#298)
- The web UI ships its own copies of the Outfit and JetBrains Mono fonts. It used to load them from Google Fonts, which meant every browser that opened OneSearch made a request to Google. (#298)
- The README and docs were checked page by page against the code and corrected. That covers CLI examples that didn't run, missing API endpoints and status codes, the contributor setup steps, and newer features that weren't documented, such as the Markdown Rendered/Raw switch and the Download button. (#299)
- Updated frontend dependencies. (#293)

### Fixed

- The **Weekly (Sunday 2:00 AM)** schedule actually ran on Monday, and weekday numbers in advanced cron were all one day late. Weekdays now follow standard cron: `0` and `7` are Sunday, `1` is Monday. If you have a schedule that uses weekday numbers, it will move one day earlier to the day it always claimed to run. Names like `mon`, `sun` or `fri-sun` run on the same days as before. The one exception is a step on a named weekday, such as `mon-fri/2`: the step used to be ignored and is now applied. (#298, #304)
- A slow `ffprobe` run could use up the whole extraction time limit, and the file was then recorded as failed instead of being indexed by filename. The probe now gives up earlier so the fallback still happens. (#304)
- `docker-compose.legacy.yml` now turns off Meilisearch's own usage analytics, the same as the default single-container setup already did. (#298)

### Security

- Custom source IDs sent to the API are now limited to letters, numbers, hyphens and underscores. Before this, a signed-in admin could create a source whose ID pointed stored image previews, and their cleanup, at a directory outside the preview folder. Preview storage also refuses any source directory outside that folder, which covers sources created before this change. (#296)
- Updated PyJWT, pypdf, urllib3 and Mako to patched releases addressing the open Python dependency advisories. (#285, #286, #287, #291)
- Updated brace-expansion and source-map-js in the frontend to patched releases. (#290, #292)

---

## [1.5.0] - 2026-10-03

### Added

- Markdown previews now render tables, strikethrough, task lists and autolinks. (#271, #276)
- Switch between Rendered and Raw on Markdown documents. Raw shows the original file text, including front matter, comments, key order and line numbers. (#273, #278)
- Browse folders for local sources under `ALLOWED_SOURCE_PATHS`, or enter a path manually and test it before saving. (#262, #279)

### Fixed

- Document previews follow Light, Dark and System mode. Markdown text, links and inline code are readable in light mode, and code blocks use the matching theme. (#277)
- Search query matches now appear in Markdown Rendered and Raw, including inline formatting and fenced code.
- Large Raw files use plain text pages instead of syntax highlighting the whole file. Paging preserves the source text and original line numbers.
- Raw refuses oversized responses even when a file grows after indexing. Raising the preview limit retries the fetch instead of keeping the old refusal. (#278)
- Add/Edit Source controls stay reachable when browsing long folder lists.
- Opening a different document resets the content view to Rendered, including when returning with browser Back.
- Markdown tables inside code fences keep their rows on separate lines. (#278)
- Raw and Download show the API's error message, including when a remote agent is unavailable. (#278)

### Changed

- Frontend changes now run lint, tests and a production build in CI.
- Updated Python, frontend and documentation dependencies.

---

## [1.4.0] - 2026-09-08

### Remote indexing agents (the big one)

Until now, OneSearch could only index what you mounted into the server. Files on a laptop that isn't always on, a NAS you'd rather not NFS-mount, or the Windows box across the house needed a mount before you could search them.

Now you can run an agent on that machine, connect it to your OneSearch server, and choose which directories to add as sources. Nothing to expose on the remote machine, no mounting its disks on the server.

This one's been a long time coming. It started as a comment on the v1.0 launch post, went into planning back in March, and the branch has been cooking since July. Easily the biggest thing we've shipped since launch.

### Added

- Remote indexing agents for directories on other machines. Enroll an agent with a one-time code, approve it from the admin console, and add its directories as sources. Connections are outbound from the agent to your server.

- Per-agent allowed roots limit which directories OneSearch can access. Agents need admin approval before processing jobs, and you can disable or permanently revoke them from the console.

- Per-source extraction settings. Extract on the agent and send the results to the server, or stream files into temporary server-side storage for extraction there.

- Scheduled scans for remote sources using the existing global default or per-source schedule. If an agent misses a scan while offline, OneSearch keeps one pending catch-up scan for when it reconnects.

- Agent administration with connection status, last contact, version information, and recent jobs with status labels and timestamps.

- Availability labels on remote sources and search results when their agent is offline, disabled, or revoked. In relevance sorting, available sources get preference among near-equal results on the current page. Explicit sorts, such as date or name, are unchanged.

- Stored image previews for remote files. Indexed content and stored previews remain available when the agent is unavailable; downloading an original still requires a connected, approved agent.

- Optional source deletion when revoking an agent. By default, sources and their indexed content stay in OneSearch. You can choose to remove them, or retry any remaining cleanup later. Neither option deletes files from the remote machine.

- Native agent packages for Linux amd64, Linux arm64, and Windows x64, plus a Docker image for Linux amd64 and arm64.

- Signed release manifests and agent update checks. Automatic installation is off by default. Native agents can self-update when configured with the updater service and auto-update enabled; Docker agents only notify you and never replace their own image.

- Setup and API documentation covering enrollment, allowed roots, extraction modes, scheduling, updates, and remote-file availability.

### Before enabling remote agents

Remote agents are optional and disabled by default. Existing server-mounted sources continue to work as before.

For native agents, automatic updates require the documented service setup. For Docker agents, update the image through your normal pull-and-recreate workflow.

Remote embedded RAW previews are not supported in this release.

---

## [1.3.1] - 2026-08-21

### Security

- Updated Pillow and pypdf to patched releases addressing the open Python dependency advisories.
- Updated brace-expansion, nanoid, PostCSS, React Router, and related frontend packages to patched releases. The resulting frontend dependency tree reports no known vulnerabilities through `npm audit`.

---

## [1.3.0] - 2026-07-06

### Added

- True interval-backed scan schedules: "every N minutes/hours/days" now fires exactly N units after the schedule is set, instead of converting to a cron expression that only runs on clock boundaries (e.g. an hourly interval used to always land on the top of the hour, no matter when it was created). Closes #220.
- A global default scan schedule under Settings → Scheduling. Any source can opt in with a "Use global default" toggle instead of managing its own schedule. A source's own schedule is preserved (not discarded) while following the default, and reappears automatically if the toggle is turned back off. Closes #131.
- The Sources list now shows a small link icon next to any source following the global default, so you can tell at a glance without opening the edit form.
- A one-click migration prompt on the source edit form: if a source's existing cron schedule looks like a fixed interval from before true intervals existed (e.g. `0 */3 * * *`), you're offered a one-click "Switch to true interval" conversion.
- A no-mock integration test exercising `SchedulerService` against a real APScheduler instance and a real temporary database. Closes #99.

### Fixed

- The Sources list no longer shows a stale effective schedule after changing the global default in Settings. It now updates immediately instead of requiring a manual page refresh.
- The "Following the global default" preview on the source edit form now shows the actual current global default when toggling the setting on, instead of whatever the source's own schedule happened to be before the edit.
- Interval units now read correctly for a value of 1 ("Every 1 minute" instead of "Every 1 minutes").
- Settings → Scheduling now validates the global default schedule the same way a per-source schedule is validated, instead of silently accepting an invalid cron expression or interval that would then quietly break scheduling for every source following the default.
- `next_scan_at` is now computed correctly for sources following the global default even without a live scheduler attached (e.g. in test or headless environments), matching how sources with their own schedule already behaved.
- Fixed a performance issue where resolving each source's effective schedule re-queried app settings once per source instead of once per request.
- The schedule schema now rejects a true interval with only one of value/unit set instead of silently treating it as no schedule.
- Selecting "Advanced cron..." with an empty box no longer counts as a schedule change - it no longer risks silently clearing an existing schedule if saved before typing anything.

---

## [1.2.1] - 2026-06-21

### Security

- Updated PyJWT to 2.13.0.
- Pinned frontend Babel core to a patched version.
- Hardened source path validation for blank input and symlink escape cases.

---

## [1.2.0] - 2026-06-20

### Added

- Added authenticated document downloads from the document page. OneSearch now creates short-lived signed download links, validates that the indexed file still belongs to its configured source, and lets the browser stream the original file directly instead of buffering it in JavaScript. (#224)
- Added Admin → Settings → Indexing controls for text, PDF, and Office extraction size limits, with saved settings applied at runtime instead of requiring an app restart. (#230)
- Made too-large text/PDF/Office failures easier to recover from: raise the matching size limit in settings, then use **Clean** or reindex to retry the affected files. (#130)

### Changed

- Upgraded React and React DOM to v19. (#144)
- Upgraded Tailwind CSS to v4 and moved the frontend theme setup to Tailwind’s CSS-first configuration in `src/index.css`. (#150)
- Updated backend dependencies including `python-multipart`, `starlette`, and `pypdf`. (#226, #228, #229)
- Updated frontend development docs for the React 19 and Tailwind 4 setup. (#144, #150)
- Updated contributor and development docs for the current uv workspace commands, Node 22 frontend tooling, Docker Compose modes, and backend-only Meilisearch setup.
- Clarified include/exclude pattern examples so UI and CLI users avoid comma-containing brace globs such as `**/*.{md,txt}`. Use separate comma-separated patterns instead, like `**/*.md, **/*.txt`. (#232)

### Fixed

- Fixed exclude patterns for nested descendants inside matching directories. Patterns such as `**/node_modules/**` and `**/.st*/**` now exclude files below matching nested folders instead of only matching the folder path itself. (#225)
- Fixed Syncthing-style hidden folders and files such as `.stfolder`, `.stignore`, and `.stversions` not being excluded reliably. (#225)
- Fixed runtime text extraction limits being missed by Markdown, RTF, and subtitle extractors after changing the new text size setting. (#130, #230)
- Fixed document downloads from smoke/LAN deployments by returning same-origin relative signed URLs instead of absolute URLs tied to the backend request host. (#224)
- Fixed **Copy path** on non-HTTPS/LAN browser sessions by adding a clipboard fallback.
- Fixed the OneSearch header logo not resetting the current search when clicked from an already-open no-results search page.
- Reduced the brief search result skeleton flash for very fast no-result searches.

---

## [1.1.1] - 2026-06-19

### Changed

- Expanded failed-file cleanup into a **Clean** action that removes missing or no-longer-matching failed files, retries files that still belong to the source, reports resolved/still-failed/skipped counts, and uses the per-source indexing lock to avoid racing scheduled or manual indexing.

### Fixed

- Fixed oversized Pillow decompression-bomb images getting stuck as hard failures by falling back to metadata-only image indexing.

---

## [1.1.0] - 2026-06-10

### Added

- Added source path preflight testing so users can check a root path before saving it. The test reports whether OneSearch can see the path, whether it is inside allowed roots, whether it exists, whether it is a directory, and whether the container can read it. (#183)
- Added clearer Docker path guidance in the source form and docs, including host-path hints for common `/mnt/...` and Windows drive-letter mistakes. (#183)
- Added Light, Dark, and System appearance modes in Settings while preserving accent color presets and custom hue controls. (#38)
- Added a friendlier custom interval scan schedule UI for minutes, hours, and days, while keeping advanced cron available for power users. (#131)
- Added Podman deployment notes covering `podman compose`, rootless permissions, SELinux labels, and container source paths.

### Changed

- Softened the focused search box border and glow so keyboard focus is visible without overpowering the page. (#132)
- Clarified that custom interval schedules currently run on cron clock boundaries. (#131)
- Fully qualified Docker Hub base images in the Dockerfile so Docker builds still work and stricter Podman installs do not rely on short-name registry configuration.

### Fixed

- Fixed relative schedule times in the UI by treating API timestamps without timezone suffixes as UTC.
- Fixed custom interval schedule editing so saved interval cron patterns reopen as interval controls instead of dropping users into advanced cron. (#131)
- Fixed the custom interval number field so it can be cleared normally while still validating before save. (#131)

---

## [1.0.5] - 2026-06-08

### Changed

- Upgraded frontend linting to ESLint 10 and migrated from `.eslintrc.cjs` to flat config.
- Updated the Docker frontend build stage to Node 22 for ESLint 10 tooling compatibility.
- Upgraded frontend build tooling to Vite 8 and @vitejs/plugin-react 6.
- Preserved the lazy-loaded DocumentPage split by keeping markdown and syntax-highlighter packages out of the eager React vendor chunk under Vite 8.
- Hardened EPUB and CBZ extraction with uncompressed archive entry limits and clean metadata-only fallback for oversized compressed archives.

---

## [1.0.4] - 2026-06-07

### Changed

- Upgraded lucide-react to v1, react-syntax-highlighter to v16, eslint-plugin-react-hooks to 7.1, and TypeScript to 6 for focused frontend dependency compatibility.
- Added narrow React Hooks lint exceptions for intentional auth/bootstrap and settings draft synchronization effects.
- Added TypeScript 6 deprecation handling for the existing frontend path alias configuration.

---

## [1.0.3] - 2026-06-07

### Changed

- Updated focused frontend dependencies for Radix UI, TanStack Query, date-fns, tailwind-merge, TypeScript ESLint, autoprefixer, and PostCSS while leaving major framework/tooling migrations for separate tracked issues.
- Updated the MkDocs git revision date plugin requirement to allow 1.5.3.

---

## [1.0.2] - 2026-06-06

### Added

- Added Docker `PUID` and `PGID` support so the runtime user can match host users or shared groups for mounted volumes.

### Fixed

- Fixed live-source indexing crashes when a file disappears after scanning but before extraction.
- Fixed Meilisearch indexing failures caused by datetime values in nested document metadata.
- Improved malformed Markdown frontmatter handling so the markdown body is still indexed as plain content.

---

## [1.0.1] - 2026-06-04

### Security

- Updated `react-router` and `react-router-dom` to 6.30.4 for the protocol-relative redirect advisory.
- Updated FastAPI and Starlette so Starlette is 1.0.1, fixing the Host header/request URL path advisory.

---

## [1.0.0] - 2026-06-03

### Added

- Added `docker-compose.legacy.yml` for existing and advanced installs that want to keep Meilisearch as a separate service.

### Changed

- Managed Meilisearch is now the default Docker deployment. New installs use a single OneSearch container with the search engine managed internally.
- The default `docker-compose.yml` now stores the bundled Meilisearch index in `onesearch_index:/app/meili_data`.
- The legacy external Meilisearch compose setup remains supported, but is no longer the recommended new-install path.
- Installation, upgrade, and migration docs now distinguish new managed installs from existing two-container installs.

---

## [0.15.1] - 2026-06-03

### Security

- Updated `idna` to address CVE-2026-45409 / GHSA-65pc-fj4g-8rjx.
- Hardened source path validation so paths outside configured allowed roots are rejected before filesystem existence/type checks.
- Added canonical path validation for source roots to guard against symlink escapes from allowed directories.
- Replaced raw internal exception details in status and Meilisearch health fallbacks with generic client-facing messages while preserving server-side logging.

### Changed

- Removed unused Codecov upload from backend CI while keeping local coverage output in test logs.
- Updated documentation and GitHub Actions maintenance dependencies.

---

## [0.15.0] - 2026-05-16

### Added

- Added RTF indexing with readable text extraction.
- Added EPUB indexing with book metadata and ordered spine text extraction.
- Added subtitle indexing for SRT, WebVTT, and ASS/SSA files.
- Added CBZ comic indexing with page counts, naturally sorted page lists, and ComicInfo.xml metadata.
- Added image indexing for JPG, PNG, WebP, GIF, TIFF, and related browser-viewable image formats.
- Added RAW photo indexing for CR2, CR3, NEF, ARW, RAF, ORF, RW2, and DNG files.
- Added optional RAW metadata extraction via exiftool, including camera make/model, lens, ISO, aperture, exposure, focal length, dimensions, and date taken.
- Added optional media metadata indexing for audio/video files with ffprobe when available.
- Added metadata-only indexing for unsupported file types so unknown files can still be found by filename, path, source, extension, size, and modified time.
- Added authenticated image previews on document detail pages.
- Added RAW embedded JPEG previews, including support for selecting the largest embedded JPEG when RAW files contain multiple thumbnails/previews.
- Added format-aware document detail views for photos, RAW images, media files, comics, EPUB, RTF, and subtitles.
- Added photo metadata cards for camera, lens, ISO, aperture, exposure, focal length, date taken, and dimensions.
- Added media metadata cards for title, artist, album, date, duration, codecs, bitrate, dimensions, frame rate, sample rate, and channels when available.
- Added comic detail cards and page listings for CBZ files.
- Added long text preview pagination for large extracted text documents.
- Added search match highlighting and match navigation in readable document previews.
- Added Admin Settings controls for Appearance, File Previews, Indexing, and Search.
- Added configurable preview and extraction limits for image/RAW metadata, media probing, EPUB extraction, CBZ extraction, long text pagination, and readable preview page size.
- Added settings for unsupported-file behavior, RAW metadata extraction, media metadata extraction, GPS metadata indexing, image previews, RAW previews, and preview size limits.
- Added native tooltips for search filters, settings controls, source form fields, and source actions.
- Added rich media document type filters to search.

### Changed

- Search filters now show by default instead of only after typing a query.
- Search type filtering now includes RTF, EPUB, subtitles, comics, images, RAW images, media, and metadata-only files.
- Settings are organized into compact Appearance, File Previews, Indexing, and Search sections.
- GPS metadata remains disabled by default and must be explicitly enabled before photo location metadata is indexed.
- Optional media and RAW metadata probing now fall back cleanly to metadata-only indexing when tools are unavailable or probing fails.
- Docker runtime now includes exiftool so container installs can extract RAW metadata in Auto mode.
- Large or unsupported image/RAW files now fall back to metadata-only indexing instead of failing the whole indexing run.
- Existing document preview behavior is preserved for text, markdown, code, PDF, and Office documents.

### Fixed

- Fixed RAW previews that used a tiny embedded thumbnail when a larger embedded preview was also available.
- Fixed RAW metadata coverage for RAW files that Pillow can identify but exiftool can describe more completely.
- Fixed preview handling for live Meilisearch document objects.
- Fixed long text pagination for very large single-block or newline-heavy text content.
- Fixed subtitle parser edge cases around cue blocks, WEBVTT notes/styles, and ASS override text.
- Fixed RTF unicode escape handling.
- Fixed EPUB extraction so non-text spine items such as cover images are skipped.
- Fixed CBZ page sorting so numbered pages sort naturally.
- Fixed image metadata fallback behavior for oversized, unreadable, or unsupported image files.

---

## [0.14.0] - 2026-05-06

### Added

- Added full reindex support to the CLI and Admin Sources UI for managed Meilisearch migrations or index repair.

### Fixed

- Full reindex now validates that the source path exists before clearing existing index metadata.

### Changed

- Updated managed Meilisearch migration docs to require full reindexing after cutover.

---

## [0.13.2] - 2026-05-06

### Fixed

- Cache-busted the favicon link so browsers stop showing the old tab icon after the logo update.

---

## [0.13.1] - 2026-05-06

### Changed

- Added the new OneSearch logo to the README, browser favicon, and app header. The in-app logo now follows the active accent hue.
- Cleaned up frontend context exports and localStorage initialization so the full frontend lint check passes again.

---

## [0.13.0] - 2026-05-03

### Added

- **Managed Meilisearch mode** - added an opt-in single-container mode where OneSearch starts Meilisearch inside the app container. Existing two-container installs keep working as before, and the docs now include a safe migration guide.
- **Meilisearch contract coverage** - added a live integration test against Meilisearch v1.12 so client/API mismatches are caught earlier.

### Fixed

- **Source cleanup in Meilisearch** - replaced the unsupported delete-by-filter client call with the supported `delete_documents(..., filter=...)` API.
- **Bundled Meilisearch on ARM64** - fixed the Dockerfile so the bundled Meilisearch binary works on both amd64 and ARM64 builds.

---

## [0.12.1] - 2026-04-23

### Fixed

- **Release automation** - fixed the shared release workflow so GitHub can start it cleanly again, and pinned `eslint-plugin-react-refresh` to an ESLint 8-compatible version so Docker image builds no longer fail during `npm ci`.

---

## [0.12.0] - 2026-04-23

### Added

- **Standalone CLI auth flow** - `onesearch login`, `logout`, and `whoami` now support interactive username/password login for humans and direct token storage for scripts.
- **Live CLI startup panel** - bare `onesearch` now shows a Rich startup banner with backend URL, auth state, server status, version mismatch hints, and actionable first-run guidance.
- **CLI integration tests** - added Python-level auth integration coverage for login, token reuse, and unauthenticated `whoami` behavior.

### Changed

- **Shared release pipeline** - the Docker image and `onesearch-cli` package now build from the same tagged release workflow and stay on the same version.
- **CLI CI verification** - CI now runs CLI tests and builds the `onesearch-cli` distribution artifacts on normal pushes and pull requests.
- **CLI docs** - installation, configuration, and examples now describe the standalone package as the primary UX and Docker `exec` as the fallback path.

---

## [0.11.1] - 2026-03-25

### Fixed

- **Stale failed files** - files deleted or moved after scanning were stuck in the Failed Files list indefinitely. The indexer now handles `FileNotFoundError` mid-index and lets the normal deletion logic clean them up. A "Clear stale" button on the Status page lets you manually flush existing stale entries.

### Security

- Bumped pypdf 6.9.0 → 6.9.2 (inefficient stream decoding, CVE)
- Bumped flatted 3.3.3 → 3.4.2 (prototype pollution)
- Upgraded @typescript-eslint 6.x → 8.x (minimatch ReDoS)

### Maintenance

- Added CodeQL scanning for Python and TypeScript
- Added Dependabot version update config for pip, npm, and GitHub Actions

---

## [0.11.0] - 2026-03-21

### Added

- **Search settings** - configurable results per page, sort order, snippet length, display density, and metadata visibility. All preferences persist to localStorage. New "Search" section in Admin -> Settings with segmented buttons, toggles, and a sort dropdown.
- **Keyboard shortcuts** - `/` or `Ctrl+K` (`Cmd+K` on Mac) to focus search, `Escape` to clear or blur, arrow keys to navigate results, `Enter` to open. Shortcut hint in the search box now shows the correct modifier for your OS.
- **Backend sort and snippet length** - search API accepts `sort` (validated against allowed fields) and `snippet_length` (50-1000) parameters. Sort is passed through to Meilisearch; snippet length controls both the crop and the response truncation.

### Fixed

- **Search box focus ring** - removed the 1px spread that was overlapping the search icon. Focus state now uses only the soft glow.
- **Flaky timestamp test** - `test_update_source_success` was comparing `updated_at != created_at`, which fails when both happen within the same millisecond. Changed to `>=`.

---

## [0.10.0] - 2026-03-18

### Added

- **Accent color theming** - OneSearch has now cycled through cyan, indigo, and amber in the span of three releases. Rather than shipping a fourth opinion, this release lets you pick. Five presets (Amber, Indigo, Cyan, Teal, Rose) plus a 0-360 hue slider for the truly indecisive. Find it in Admin -> Settings. Choice persists to localStorage and is applied before first paint via an inline script, so no amber flash if you're an indigo person.

---

## [0.9.1] - 2026-03-14

### Changed

- **Brand color switched to amber** - replaced indigo accent with warm amber, warm-tinted neutral backgrounds to match. CSS-only change via custom properties.

---

## [0.9.0] - 2026-03-14

### Changed

- **UI redesign** — full design audit pass. Replaced cyan accent palette with indigo, removed all glow/shimmer effects, dropped the hero section (search box is now the first element), replaced StatusPage metric cards with a compact inline status bar.
- **Container queries** — SourcesPage table and DocumentPage metadata grid now respond to their container width instead of the viewport. Columns were toggling at the wrong breakpoints due to the admin sidebar taking ~224px.
- **Lazy-loaded DocumentPage** — split off into its own chunk via `React.lazy`. Switched from full Prism to PrismLight with explicit language registration, significantly reducing the initial bundle.
- **Release script** — `scripts/release.py` handles version bumps across all 5 files, CHANGELOG promotion, git tag, push, and GitHub release creation in one command.
- **Backend tests on all PRs** — removed path filter from CI so the required check always runs and doesn't block merges on frontend-only PRs.

### Fixed

- **Accessibility** — added `aria-label` to the search input, 44px minimum touch targets on sources table action buttons, focus rings on interactive elements, `prefers-reduced-motion` support.
- **CLI version drift** — CLI package was stuck at 0.7.x while the rest of the project was at 0.8.0.

---

## [0.8.0] - 2026-03-08

Code and config files are now searchable by type, plus a security update for pypdf.

### Added

- **Code and config file types** — `.py`, `.js`, `.go`, `.sh` etc are now indexed as `code`; `.yaml`, `.toml`, `.json`, `.env` etc as `config`. Both show up as filter options in the search UI. (#102)
- **More supported extensions** — `.mjs`, `.cjs`, `.cs`, `.swift`, `.kt`, `.fish`, `.lua`, `.env` added to the indexer.
- **3 new extractor tests** — covering type classification for code, config, and plain text files.

### Changed

- **Extension → type is now a single dict** — previously three separate lists had to be kept in sync. Now `SUPPORTED_EXTENSIONS` is derived automatically from the type map; one place to edit.

### Security

- **pypdf 6.6.2 → 6.7.5** — fixes several CVEs where malformed PDFs could exhaust RAM or cause infinite loops. (#106)

### Issues Closed

- #102, #106

---

## [0.7.3] - 2026-02-13

Small fixes and better test coverage.

### Fixed

- **Schedule display updates immediately** — changing a source's scan schedule (e.g. daily → hourly) now updates the "Next: in Xh" text right away instead of requiring a page refresh. (#101)

### Added

- **Custom favicon** — replaced the default Vite logo with a proper OneSearch icon (cyan search icon). (#103)
- **Scheduler tests** — 24 new tests covering `validate_schedule`, `resolve_cron`, `calculate_next_run_time`
- **Source scheduling API tests** — 8 new tests for `next_scan_at` behavior on create/update

### Issues Closed

- #101, #103

---

## [0.7.2] - 2026-02-07

Big hardening pass based on a thorough code review. Auth actually works now, endpoints are protected, and a bunch of security/performance/UX issues are cleaned up.

### Security

- **Enforce auth on all API endpoints** — search, sources, status endpoints now require a valid JWT. Previously auth was decorative — JWT existed but nothing checked it. (#71)
- **CORS is now configurable** — set `CORS_ORIGINS` env var instead of allowing all origins. Empty = same-origin only (the default for Docker deployments). (#73)
- **Source path restriction** — new `ALLOWED_SOURCE_PATHS` env var (default: `/data`) prevents adding sources from arbitrary filesystem paths. (#75)
- **Don't leak error details** — reindex errors now return a generic message instead of internal stack traces. (#76)
- **Don't log database URL** — health endpoint and startup logs no longer expose the full DB connection string. (#77, #88)

### Fixed

- **SQLite check_same_thread** — only applied when actually using SQLite, so Postgres/MySQL work too. (#72)
- **SQLite WAL pragma** — now attached to the engine instance instead of globally, so it works correctly with connection pooling. (#87)
- **Rate limiter memory leak** — stale IPs are now pruned every 5 minutes instead of accumulating forever. (#81)
- **Health endpoint returns 503** — when Meilisearch is unreachable, health now returns 503 instead of 200 with errors buried in the response body. (#86)
- **chown /app/data on startup** — entrypoint.sh now fixes ownership before running migrations, preventing permission errors on mounted volumes. (#74)
- **Remove stale Dockerfiles** — backend/Dockerfile and frontend/Dockerfile were leftover from before the unified build. Removed. (#91)
- **Remove test bind mount** — docker-compose.yml had an uncommented `./local_docs` mount that would fail on fresh installs. (#90)

### Performance

- **SQL aggregation for source status** — replaced Python-side counting of all IndexedFile rows with proper SQL COUNT/CASE queries. (#78)
- **SQL count for source deletion** — replaced loading all indexed files into memory just to count them. (#79)

### Frontend

- **401 auto-redirect** — expired tokens now clear auth state and redirect to login instead of showing a broken page. (#82)
- **Search state restoration** — back-navigation from document view restores your search query and filters via URL params. (#83)
- **Mutation error reset** — stale error banners in source add/edit dialogs now clear when reopening. (#84)
- **Login page loading order** — loading spinner now shows before checking auth state, preventing a flash of the login form. (#85)
- **Admin index redirect** — `/admin` now redirects to `/admin/sources` instead of showing a blank page. (#93)
- **404 catch-all** — unknown routes redirect to home instead of showing a blank page. (#94)
- **Clipboard error handling** — copy-path button no longer throws on non-HTTPS contexts. (#95)
- **Dynamic version display** — admin sidebar now shows version from package.json instead of hardcoded v0.3.0. (#92)
- **Removed asyncio.set_event_loop** — was unnecessary and could cause issues with concurrent requests. (#80)

### Nginx

- **Proxy API docs** — `/docs`, `/redoc`, `/openapi.json` are now proxied to the backend. (#89)

### Issues Closed

- #71 through #95

---

## [0.7.1] - 2026-02-07

Hotfix for critical deployment bugs found during first real Proxmox CT install. The app basically couldn't start in Docker.

### Fixed

- **SQLite URL path format** — default DATABASE_URL used 3 slashes (relative path) instead of 4 (absolute path), so SQLAlchemy couldn't find `/data/onesearch.db`. Fixed everywhere: config.py, docker-compose.yml, .env.example, docs. Also fixed the path itself from `/data/` to `/app/data/` to match the Dockerfile. (#69)

- **Alembic hardcoded database path** — alembic.ini had a hardcoded `sqlalchemy.url` that could conflict with the DATABASE_URL env var. Removed it — env.py already sets the URL programmatically from app settings. (#68)

- **APScheduler pickle crash when adding sources** — the SQLAlchemy job store tried to pickle scheduled jobs, but bound methods referencing the engine can't be pickled. Switched to in-memory job store since `_sync_all_jobs` already rebuilds everything from the Source table on startup. (#70)

### Issues Closed

- #68, #69, #70

---

## [0.7.0] - 2026-02-05

Milestone 1 complete. All core features are in — search, indexing, auth, scheduling, document preview.

### Added

- **Basic Authentication** - JWT-based auth with setup wizard, login page, protected routes, rate limiting. Config: `SESSION_SECRET`, `SESSION_EXPIRE_HOURS`, `AUTH_RATE_LIMIT`.

- **Scheduled Indexing** - APScheduler-based background indexing with per-source cron schedules. Presets (@hourly, @daily, @weekly) or custom cron expressions. Per-source locking prevents concurrent indexing (409 on conflict). Config: `SCHEDULER_ENABLED`, `SCHEDULE_TIMEZONE`.
  - Schedule picker in source add/edit form
  - Schedule column and next scan time in sources table
  - Next scan info on status page

### Fixed

- **Security: Replaced python-jose with PyJWT** - python-jose depends on ecdsa which has an unfixed timing attack vulnerability (CVE-2024-23342). PyJWT does not have this dependency.

### Dependencies

- bcrypt, PyJWT (authentication)
- APScheduler (scheduled indexing)

### Issues Closed

- #50 - Scheduled indexing
- #53 - Basic authentication

### Pull Requests

- #57 - Add basic authentication
- #60 - Scheduled indexing with APScheduler

---

## [0.6.0] - 2026-02-04

### Added

- **Office Document Support** - Added extractors for Microsoft Office formats
  - `.docx` (Word) - extracts paragraphs, tables, and metadata
  - `.xlsx` (Excel) - extracts all cell values across sheets
  - `.pptx` (PowerPoint) - extracts slide text and speaker notes
  - New config options: `MAX_OFFICE_FILE_SIZE_MB`, `OFFICE_EXTRACTION_TIMEOUT`
  - Better error handling for password-protected and corrupted files

- **Document Preview Page** - Click any search result to view full content
  - Syntax highlighting for code files via Prism.js
  - Markdown rendering with code block support
  - Keyboard shortcut: Escape to return to search
  - Clickable search result cards

### Fixed

- **Security Vulnerabilities** (PR #49)
  - Updated `pypdf` to >=6.6.2 (fixes CVE-2026-24688: infinite loop in bookmarks)
  - Updated `python-multipart` to >=0.0.22 (fixes CVE-2026-24486: path traversal vulnerability)
  - Updated `react-router-dom` to ^6.30.3 (fixes HIGH severity XSS via open redirects in @remix-run/router)

- **Dependabot Security Alerts** (PR #56)
  - Updated `urllib3` to 2.6.3 (fixes CVE: decompression bomb safeguards bypass)
  - Override `prismjs` to 1.30.0 (fixes DOM Clobbering vulnerability)

- Memory leak in keyboard event listener cleanup
- Error messages that leaked internal implementation details
- Resource cleanup for Excel file extraction

### Changed

- Search results are now clickable cards instead of static displays
- Added Office file types (docx, xlsx, pptx) to the search filter dropdown

### Dependencies

- python-docx, openpyxl, python-pptx (backend)
- react-markdown, react-syntax-highlighter (frontend)

### Issues Closed

- #51 - Office document extractors
- #52 - Document detail/preview page

### Pull Requests

- #49 - fix: Update dependencies to address security vulnerabilities
- #55 - Office doc support + document preview page
- #56 - fix: Address Dependabot security alerts

---

## [0.5.0] - 2025-12-25

### Added

- **Unified Docker Image** - Single `onesearch` image containing frontend, backend, and CLI
  - Multi-stage Dockerfile for optimized builds (~410MB)
  - Supervisord manages nginx + uvicorn processes
  - Pre-built images available on GHCR and Docker Hub

- **GitHub Actions CI/CD** - Automated Docker image builds on release
  - Publishes to `ghcr.io/demigodmode/onesearch`
  - Publishes to `docker.io/demigodmode/onesearch`
  - Multi-platform builds (linux/amd64, linux/arm64)
  - Semantic versioning tags (e.g., `0.5.0`, `0.5`, `latest`)

### Changed

- Simplified docker-compose.yml to use single unified image
- Updated README with pre-built image installation instructions

### Closes

- #47 - Unified Docker image with GitHub Actions CI/CD

### Pull Requests

- #48 - feat: Unified Docker image with GitHub Actions CI/CD

---

## [0.4.0] - 2025-12-24

### Added

- **Web UI** - Complete React frontend with full API integration
  - **SearchPage** - Real search with debounced queries, source/type filters, pagination, highlighted snippets, keyboard shortcut (Cmd+K)
  - **SourcesPage** - Full CRUD operations for sources with add/edit/delete dialogs, reindex button with progress indicator
  - **StatusPage** - Health monitoring with API server status, Meilisearch connection, aggregate stats, per-source metrics, expandable failed files list
  - Auto-refresh polling (30 seconds) via TanStack Query
  - Loading skeletons, error states, and empty states throughout

- **UI Components** - shadcn/ui component library with 10 core components (Button, Input, Dialog, Card, Badge, Table, Select, Label, Alert, Separator)

- **API Client** - TypeScript API client with TanStack Query hooks for all endpoints

- **React Router** - Client-side routing with MainLayout and AdminLayout

### Changed

- Backend now reads version dynamically from `pyproject.toml` via `importlib.metadata`
- All package versions synchronized to 0.4.0

### Fixed

- XSS vulnerability in search result snippets (sanitized HTML)
- Filter injection in Meilisearch queries (escaped with `json.dumps`)
- Crash on undefined `failed_files` in status responses
- Documentation accuracy issues (ports, install commands, Docker paths)

### Closes

- #15 - React Router and TanStack Query setup
- #16 - SearchPage implementation
- #17 - SourcesPage implementation
- #18 - StatusPage implementation
- #19 - shadcn/ui components
- #22 - README and user documentation
- #23 - API client and hooks
- #24 - Backend tests

### Pull Requests

- #37 - feat(frontend): Setup React frontend scaffold with routing and state
- #39 - feat(frontend): Add shadcn/ui components and API client
- #40 - docs: Fix documentation accuracy issues
- #41 - feat(frontend): Implement SearchPage, SourcesPage, and StatusPage

---

## [0.3.0] - 2025-12-19

### Added

- **CLI Enhancements**
  - Path validation for `source add` command (use `--no-validate` for Docker container paths)
  - `--quiet` / `-q` global flag to suppress non-essential output
  - Configuration info displayed in `health` command

### Fixed

- `Console(quiet=True)` invalid parameter - now uses `io.StringIO` for quiet mode

### Closes

- #29 - CLI source management commands
- #30 - CLI search command
- #31 - CLI status and health commands
- #32 - CLI configuration and polish

### Pull Requests

- #36 - fix(cli): Address minor gaps in CLI implementation

---

## [0.2.0] - 2025-12-11

### Added

- **CLI Implementation** - New command-line interface for OneSearch
  - `onesearch source list|add|show|delete|reindex` - Manage search sources
  - `onesearch search <query>` - Full-text search with filters
  - `onesearch status [source_id]` - View indexing status
  - `onesearch health` - System health check
  - `onesearch config show|get|set|init` - Manage CLI configuration
  - Rich terminal output with tables and colors
  - JSON output mode (`--json`) for scripting
  - Cross-platform config file support
  - Environment variable support (`ONESEARCH_URL`)

### Closes

- #28 - Setup CLI package scaffold
- #29 - CLI source management commands
- #30 - CLI search command
- #31 - CLI status and health commands
- #32 - CLI configuration and polish

### Pull Requests

- #34 - feat: Implement CLI for OneSearch

---

[Unreleased]: https://github.com/demigodmode/OneSearch/compare/v1.9.0...main
[1.9.0]: https://github.com/demigodmode/OneSearch/compare/v1.8.1...v1.9.0
[1.8.1]: https://github.com/demigodmode/OneSearch/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/demigodmode/OneSearch/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/demigodmode/OneSearch/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/demigodmode/OneSearch/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/demigodmode/OneSearch/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/demigodmode/OneSearch/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/demigodmode/OneSearch/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/demigodmode/OneSearch/compare/v1.3.1...v1.4.0
[1.3.1]: https://github.com/demigodmode/OneSearch/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/demigodmode/OneSearch/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/demigodmode/OneSearch/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/demigodmode/OneSearch/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/demigodmode/OneSearch/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/demigodmode/OneSearch/compare/v1.0.5...v1.1.0
[1.0.5]: https://github.com/demigodmode/OneSearch/compare/v1.0.4...v1.0.5
[1.0.4]: https://github.com/demigodmode/OneSearch/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/demigodmode/OneSearch/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/demigodmode/OneSearch/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/demigodmode/OneSearch/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/demigodmode/OneSearch/compare/v0.15.1...v1.0.0
[0.15.1]: https://github.com/demigodmode/OneSearch/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/demigodmode/OneSearch/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/demigodmode/OneSearch/compare/v0.13.2...v0.14.0
[0.13.2]: https://github.com/demigodmode/OneSearch/compare/v0.13.1...v0.13.2
[0.13.1]: https://github.com/demigodmode/OneSearch/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/demigodmode/OneSearch/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/demigodmode/OneSearch/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/demigodmode/OneSearch/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/demigodmode/OneSearch/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/demigodmode/OneSearch/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/demigodmode/OneSearch/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/demigodmode/OneSearch/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/demigodmode/OneSearch/compare/v0.8.0...v0.9.0
[0.7.1]: https://github.com/demigodmode/OneSearch/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/demigodmode/OneSearch/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/demigodmode/OneSearch/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/demigodmode/OneSearch/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/demigodmode/OneSearch/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/demigodmode/OneSearch/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/demigodmode/OneSearch/releases/tag/v0.2.0
