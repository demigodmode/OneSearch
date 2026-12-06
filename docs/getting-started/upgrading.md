# Upgrading

Guide for upgrading OneSearch to newer versions.

## Quick Upgrade

### Using Pre-built Images

```bash
# Pull latest image
docker compose pull

# Restart services
docker compose up -d
```

If your `docker-compose.yml` dates from 1.5.0 or earlier, this won't pick up a new release. See [Upgrading from 1.5.0 or earlier](#upgrading-from-150-or-earlier) first.

### Building from Source

```bash
# Pull latest code
git pull origin main

# Rebuild and restart
docker build -t onesearch:dev .
ONESEARCH_IMAGE=onesearch:dev docker compose up -d
```

---

## Automatic Updates

OneSearch is compatible with Docker auto-update tools. Database migrations run automatically on startup, so updates can happen without manual intervention.

**Why it works:**
- Migrations run via `alembic upgrade head` in the entrypoint
- Healthchecks ensure the app is ready before marking the update successful
- Semver tags let you control update scope (patch, minor, major)

Saved source batches are stored in the OneSearch SQLite database. Keep the existing `onesearch_data` volume when upgrading so their progress and results remain available. The batch tables are added by the normal startup migration; no separate index-volume migration or reindex is required for this change.

**Common tools:**

- **Watchtower** - Automatically pulls and updates containers on a schedule
- **Diun** - Sends notifications when new images are available (doesn't auto-update)
- **Ouroboros** - Similar to Watchtower
- **Custom scripts** - Cron jobs running `docker compose pull && docker compose up -d`

**Example with Watchtower:**

```bash
docker run -d \
  --name watchtower \
  -v /var/run/docker.sock:/var/run/docker.sock \
  containrrr/watchtower \
  onesearch-app \
  --schedule "0 0 4 * * *"  # Daily at 4 AM
```

You can pin to specific tags if you want more control:
- `latest` - Always get the newest release
- `1.5` - Stay on the 1.5.x line
- `1.5.0` - Pin to a specific version (no auto-updates)

There is no major-only tag like `1`.

---

## Upgrading to 1.9.0

Nothing to set up. Pull the new image and restart as usual.

1.9.0 ships a newer search engine, Meilisearch v1.59 instead of v1.12. The index it keeps on disk has a new format, so on the first start Meilisearch converts your existing index in place. Your documents, sources and users stay as they are. On a small library this takes a second or two. On a big one, give the first start a bit longer before you worry.

If Meilisearch says the index is too old to convert, OneSearch deletes it and rebuilds it from your sources by itself. While it runs, everyone sees a banner saying search results are incomplete, with a count of sources done. Sources on a remote agent that's offline wait until the agent is back. Once only those are left, the banner goes away and admins see a note on the Status page listing them. You can turn the automatic rebuild off with `INDEX_AUTO_REBUILD=false`, see [Environment variables](../configuration/environment-variables.md).

Any other conversion failure leaves the index alone, so nothing is deleted by mistake. You'll notice it one of two ways: the Status page shows a failed upgrade and what to do, or search stays unavailable and the logs show Meilisearch restarting over and over. Recovery is manual:

- **Default setup (managed Meilisearch):** restart OneSearch. If it fails again, stop the stack, delete the search index volume and start it again.
- **Two-container setup:** restart the Meilisearch container, not OneSearch. If it fails again, stop the stack, delete the `meilisearch_data` volume and start it again.

After the index volume is gone, OneSearch rebuilds the index by itself if `INDEX_AUTO_REBUILD` is on. If it's off, run a **Full reindex** on each source.

The image is bigger than before, because the new Meilisearch binary is.

Once 1.9.0 has converted the index, an older OneSearch can't read it and won't start at all, so the whole app is down, not just search. If you need to go back to 1.8.x, stop OneSearch, delete the index volume, start the older image, then run a **Full reindex** on each source:

```bash
docker compose down
docker volume ls | grep onesearch_index   # the name starts with your compose project name
docker volume rm <that volume>
```

Only the index volume goes. Your data volume (sources, users, settings) stays.

If you run the two-container setup (`docker-compose.legacy.yml`), note that legacy mode is deprecated. It still works in 1.9.0, with your current Meilisearch. It will be removed in a future version, so plan the move with [Migrating to managed Meilisearch](migrate-to-managed-meilisearch.md). Admins see a note about this on the Status page. The 1.9.0 legacy compose file moves Meilisearch to v1.59 and converts its index on first start too. That only happens if you replace your compose file with the new one, and it's optional for now.

**Going back, two-container setup.** If you already switched to the 1.9.0 legacy compose file, its Meilisearch has converted the index to v1.59. Going back to 1.8.x means going back to Meilisearch v1.12 as well. Keep your own compose file and change only the image pins:

1. Stop the stack: `docker compose down`
2. Open your `docker-compose.yml` and change two image lines. The Meilisearch service goes back to `getmeili/meilisearch:v1.12`. The app goes back to `ghcr.io/demigodmode/onesearch:1.8.1`. You can also set that in `.env` with `ONESEARCH_IMAGE=ghcr.io/demigodmode/onesearch:1.8.1`. Leave the rest of the file alone.
3. Check your mounts before you remove anything. The app's `volumes:` should still list every source folder you added, like `/mnt/nas/docs:/mnt/nas/docs`. A full reindex reads sources from those paths inside the container, so a missing one fails. Also note your compose project name. It's the folder the stack runs from, unless you set `name:` at the top of the file, and the volume names start with it.
4. Find the index volume. In the legacy setup it's called `meilisearch_data`, with your project name in front: `docker volume ls | grep meilisearch_data`
5. Remove that volume: `docker volume rm <that volume>`
6. Start again with `docker compose up -d`, then run a **Full reindex** on each source.

Keep the app's data volume (`onesearch_data`). It holds your sources, users and settings. Only the Meilisearch index goes.

---

## Upgrading to 1.8.1

Nothing to set up. Search now also looks at a file's tags, keywords, subject and author (Markdown front matter, Office properties and PDF info). Files that are already indexed only get this after a **Full reindex** of their source on the Sources page. A normal Reindex isn't enough, because it skips files that haven't changed.

---

## Upgrading to 1.8.0

Nothing to set up. Pull the new image and restart as usual.

Startup runs a migration that adds user roles, API tokens and the audit log. The account you set up becomes an admin, and it's the only account there is until you add more from **Settings > Users**. Sessions you already have keep working until they expire. The exception is installs that never set `SESSION_SECRET`: they get signed out once, because the key they used before was a built-in one that is now replaced. After that, OneSearch keeps using a key it generated and saved in the data folder, so you don't have to do anything. If you'd rather set your own, generate one with `openssl rand -base64 32`, add `SESSION_SECRET=<that key>` to your `.env`, and restart. See [Authentication](../configuration/environment-variables.md#authentication) for more.

Code files that start with a docstring or comment get a cleaner title now. Files that are already indexed keep their old title until you run a full reindex on their source.

This release also fixes a sign-in issue with download links. See the [changelog](../about/changelog.md) for details.

---

## Upgrading from 1.5.0 or earlier

The compose files changed after 1.5.0, so do this once.

**Replace your compose file.** Up to 1.5.0, `docker-compose.yml` and `docker-compose.legacy.yml` built OneSearch from source and had the published image commented out. With one of those files, `docker compose pull` has no OneSearch image to pull and you stay on the version you built. Download the current file and copy your own lines back into it, which is usually just the source mounts under `volumes:`:

```bash
cp docker-compose.yml docker-compose.yml.bak
curl -O https://raw.githubusercontent.com/demigodmode/OneSearch/main/docker-compose.yml
# copy your source mounts over from docker-compose.yml.bak, then:
docker compose pull
docker compose up -d
```

Check which setup you have before downloading. If your current file has a separate `meilisearch` service, you're on the two-container setup, and the file to download is `docker-compose.legacy.yml`. Replacing it with the default `docker-compose.yml` would switch you to managed Meilisearch, which needs the [migration](migrate-to-managed-meilisearch.md). Your data is safe either way: the `onesearch_data`, `onesearch_index` and `meilisearch_data` volumes keep their names.

**If you used `docker-compose.managed-meili.yml`,** switch to `docker-compose.yml`. The two were identical and the copy has been removed.

**Check your `.env` for old values.** Settings such as `ALLOWED_SOURCE_PATHS`, `SCHEDULE_TIMEZONE` and the size limits used to be ignored when set in `.env`. They take effect now.

**Check schedules that use weekday numbers.** The **Weekly (Sunday 2:00 AM)** preset and advanced cron like `0 2 * * 1-5` ran one day late before. They now run on the days they say. Weekday names (`mon-fri`, `sun`) are unchanged, with one exception: a step on a name, like `mon-fri/2`, used to be ignored and is now applied.

**Reindex sources with audio or video.** The image now has `ffprobe`, so a full reindex adds tags, duration and codec details to media files that were indexed by filename only.

---

## v1.0.0: managed Meilisearch is the default setup

New installs use a single OneSearch container with managed Meilisearch. Existing two-container installs keep working; do not overwrite your existing compose file unless you intend to migrate.

If you want to migrate, back up your compose/env files, keep the OneSearch data volume mounted at `/app/data`, add the managed index volume at `/app/meili_data`, and run a full reindex for each source after startup.

If you want to stay on the two-container setup, use `docker-compose.legacy.yml`. That mode is deprecated as of 1.9.0 and will be removed in a future version. Until then it's still supported for existing installs and advanced deployments, but you manage Meilisearch version compatibility yourself.

The search index is derived from your configured sources, so it can be rebuilt if needed. The source files and OneSearch database are the important data to preserve. For the step-by-step flow, see [Migrating to managed Meilisearch](migrate-to-managed-meilisearch.md).

---

## Version-Specific Notes

Check the [Changelog](../about/changelog.md) for breaking changes and migration notes.
