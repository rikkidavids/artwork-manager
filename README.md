# Artwork Manager

NAS-local Docker app for Artwork Manager. It now includes the worker API plus the first browser UI, so scans and queue storage can run directly on the NAS without the Mac desktop app crawling folders over SMB/VPN.

Current worker build: **5.70**
Worker API: **5**

## Why This Repo Exists

This repo publishes a ready-to-run Docker image:

```text
ghcr.io/rikkidavids/artwork-manager:latest
```

Synology Container Manager can then update the worker like a normal container image. GitHub builds the image; the NAS only pulls and restarts it.

Publishing is automatic: `.github/workflows/docker-image.yml` tests every change and publishes a new image whenever `main` changes. See [Updates](#updates) for how it reaches the NAS.

Build 5.70 adds more cover sources (Settings → Artwork, where you can switch them on or off and reorder them):

- **Bandcamp**: no account needed. It takes the original upload, which is often 1200–3000px and good for independent releases.
- **fanart.tv**: hand-picked covers matched through MusicBrainz. Needs a free API key.
- **Last.fm**: the cover at its original upload size. Needs a free API key.
- **Deezer** now asks for an 1800px copy first and falls back to its usual 1000px.

Keys stay on the NAS and are never shown again. Choose Release still covers Deezer, Apple, MusicBrainz and Discogs.

Build 5.69 takes out the Find Next 5 button added in 5.68; Select, then Actions, covers it.

Build 5.67: renamed to **Artwork Manager**. The image is now `ghcr.io/rikkidavids/artwork-manager` and the container is `artwork-manager`. See "Moving to the new name" below.

Build 5.66: the Approve button says what it will do to the selected cover, e.g. **Approve + Resize to 1200** or **Approve + Make Square** (hover for the details). The Resize button shows its size too. Covers smaller than the size limit are no longer enlarged to fit it.

Build 5.65: after Convert / Resize (or any action) finishes an album, its row leaves Needs Work or Review straight away instead of lingering as Good until the next reload.

Build 5.64: with "Save cover.jpg to album folder" on, clicking an album no longer marks it Good just because its embedded cover is fine (it vanished, then the next scan put it back as Convert). Both checks now look at cover.jpg. Clicking an album also no longer clears Mark Good.

Build 5.63 is a safety release. One cover can now only ever reach one album:

- **Albums are the folders that hold the tracks.** Older builds (and the Mac app) assumed every album sat exactly at Artist/Album. Music anywhere else (Artist/Albums/Album, or a loose track in an artist folder) made the whole folder above count as one album, and approving a cover wrote it into every album inside. Disc folders (CD1, Disc 2 - Live, Side A) still belong to their album.
- **A safety check before every write.** If a folder's tracks are tagged as two or more different albums, Approve and Convert stop and say so. You can still embed anyway if it really is one album. Batch Convert skips such folders.
- **Convert / Resize keeps each track's own picture.** Discs with different art keep their art.
- **cover.jpg** is not written into a folder that also holds other albums.
- **Settings → Safety** lists any past embed that wrote into several album folders first, with a warning. Restore puts those files back exactly as they were before (if backups were on) and rechecks every album involved.
- After a full scan, albums whose folder is gone, or is no longer an album, are removed from the queue. If a large part of the library seems missing (for example the share isn't mounted), nothing is removed.
- **Rescans keep your choices:** Mark Good (until the cover changes), covers waiting for review, and Undo Last Embed.
- **Batch actions only touch the albums they apply to,** matching the counts in the Actions menu.
- **Jobs lock every album they write to**, including each album in a batch and folders inside other folders.
- The old Mac app embed endpoint is retired.

Build 5.62 flags covers that are bigger than needed (for example 3000 x 3000 when the limit is 1200) as **Too Big** in Needs Work. **Resize Current** (or Actions → Convert / Resize for many albums at once) scales them down to the Max embedded size, or the Preferred size when that's 0. Covers marked good by hand are left alone. You can turn this off in Settings → Artwork.

Also: when the album you're on gets finished in Needs Work or Review (by a batch job, Recheck or a rescan), the app now moves to the next album instead of leaving the finished one listed in italics.

Build 5.61 fixes what a full end-to-end test turned up:

- The album you're working on stays selected when it moves to another view. Before, searching an album in Needs Work jumped you to a different album as soon as its covers arrived.
- No more flicker while jobs run: background refreshes no longer clear the options, reload the cover, or re-check the files on the NAS every couple of seconds.
- Choose Release no longer stays greyed out after an import, and a link error is no longer hidden by the release search.
- Choosing a release or link whose cover you'd rejected before now brings that cover back, instead of leaving the album in Review with nothing to review.
- Undo Last Embed hides once the embed is undone. Settings > Safety marks restored backups.
- In Select mode, clicking a row ticks it (Shift-click ticks a range). The Actions menu shows how many ticked albums each action applies to.
- Clearer messages for ignored, skipped and no-results albums. Album buttons stay hidden until there's an album.
- The Settings window keeps one size between tabs. On phones, the gap under the cover options is gone.
- Mistakes like a bad link now return a normal "400" error instead of a server error.

Build 5.60 is a layout pass on the review screen:

- Cover options sit in their own full-width strip under both covers, using the space that was empty under the current cover, so they need fewer rows.
- When there are covers to review, **Approve + Embed** comes first and is the main button; Find More steps back.
- Albums with no cover yet no longer show two big empty squares; the actions and summary move up.
- The Album column gets more room on laptop screens (the Size column shows from 1440px wide; the size is also in the album summary).
- A **?** button in the header opens the shortcuts list, and the source order has a "Reset to recommended order" link.

Build 5.59 finishes moving the Mac app's tools across:

- **Settings → History**: a searchable log of approvals, embeds, restores, searches, rejections and maintenance, with a link to open each album.
- **Settings → Maintenance → Storage**: shows how much space downloaded covers use, and clears the ones you've already dealt with (rejected, approved, or album finished) plus leftover files. Covers waiting for review are never touched, and rejected covers still won't be offered again.
- **Dry run** (Settings → Artwork): Approve & Embed reports what it would change without touching any file.
- **Ask before approving a cover with a warning** can now be turned off (Settings → Artwork).
- The album summary shows whether the folder has a `cover.jpg`, and its size.
- Press **?** for the keyboard shortcuts. Settings → General → Spacing offers a roomier Comfortable layout (per browser).

Build 5.58 reworks the review screen for laptop-sized screens: the review side gets most of the width, cover options show as a grid of thumbnails with size, source and score, the action buttons stay pinned in reach while the review side scrolls, and covers scale to the screen height.

Build 5.57 adds **Ignore** (take an album out of the queue for good; rescans won't bring it back), **Rework** (send a finished or ignored album back to Needs Work for a new cover), one-click **Undo Last Embed** (when backups are on), and **Stop** for scans and batch actions, which stops after the album in progress. It also fixes the album list staying empty after a very quick scan, and batch searches and conversions not showing progress in the header.

Build 5.56 adds **Choose Release** (pick the exact edition from Deezer, Apple Music, MusicBrainz or Discogs and use its cover), importing a cover by pasting an album page link from any of those sites, **Find More** to add covers on top of the ones an album already has (covers you rejected aren't offered again), and a source search order in Settings > Artwork.

Build 5.55 fixes multi-disc albums being marked Good when a later disc had no artwork, names the disc in problem files, says when artwork sources couldn't be reached, lets you approve a saved cover while that album is still searching, moves on to the next album after finishing one, adds keyboard shortcuts (F find, A approve, R reject, S skip, C convert, N next, / search), pins the actions to the bottom of the screen on phones, and warns when the access token is missing or still a placeholder.

Build 5.54 adds Discogs as an artwork source. Paste a Discogs personal access token in Settings > Artwork (create one at discogs.com > Settings > Developers). The token stays on the NAS and is never sent back to the browser; you can also set it with `AMW_DISCOGS_TOKEN` in `.env`.

## Web App Function Plan

- **Queue:** scan the library, skip unchanged folders, filter by All / Needs Work / Review / Done, search the queue, show saved candidate counts, and keep the selected album stable while scans run.
- **Review:** compare current artwork with a candidate, search providers, cycle candidates, approve/embed, reject poor options, skip albums, mark existing artwork good, and open Google Images or the source page when manual checking is needed.
- **Artwork Sources:** Deezer, Apple/iTunes, and MusicBrainz/Cover Art Archive are built in because they are fast/free and need no user account. Discogs is available once a personal access token is saved. Covers can also be uploaded, or imported by pasting an album page link (Deezer, Apple Music, MusicBrainz, Discogs) or an image link in **Choose Release**. Sources are searched in the order set in Settings > Artwork.
- **Library Maintenance:** repair queue states against current artwork rules, clean stale saved artwork options, run deep checks, convert/save current embedded artwork, show problem files, clear and rebuild the local database, and export diagnostics from the web UI.
- **Safety:** keep token access, optional backups before embed, folder-cover saving, clear history, and eventually one-click restore.
- **Clean UI Direction:** keep the queue-left/review-right workbench, avoid dashboard clutter, put counts only where they help decisions, and keep advanced tools behind settings or a simple album tools menu.

## Synology Setup

Create a project folder on the NAS:

```sh
mkdir -p /volume1/docker/artwork-manager
cd /volume1/docker/artwork-manager
```

Download or copy these three files into that folder:

- `docker-compose.yml`
- `.env.example`
- `update_worker.sh`

Create your private settings file:

```sh
cp .env.example .env
vi .env
```

Set:

```text
AMW_TOKEN=use-a-private-token-here
AMW_MUSIC_PATH=/volume2/data/media/music
AMW_BACKUP_PATH=./backups
AMW_DATA_PATH=./data
AMW_HOST_PORT=8765
AMW_AUTO_UPDATE=true
```

Then start/update the worker:

```sh
chmod +x update_worker.sh
./update_worker.sh
```

## Updates

Once set up, there is nothing to do on the NAS. Merge a change on GitHub and it is running a few minutes later:

1. **Merge to `main`** (or push to it).
2. **GitHub tests it.** If any test fails, nothing is published and the NAS keeps running the current version.
3. **GitHub builds and publishes** `ghcr.io/rikkidavids/artwork-manager:latest` (about 3-5 minutes).
4. **GitHub tells Watchtower on the NAS to update**, asking only for this image, so your other containers are never touched.
5. **Watchtower pulls the new image and recreates the container.** Your settings, queue and backups live in `./data` and `./backups`, so they carry over.

The build number in the app's header (for example "Build 5.55") shows which version is running.

If GitHub can't reach the NAS, the build still succeeds (with a warning) and Watchtower picks up the new image on its next regular check.

### One-time setup for instant updates

**1. Use the maintained Watchtower.** The original `containrrr/watchtower` was archived in December 2025 and no longer gets fixes. In your existing Watchtower project, change only the image line; everything else stays the same:

```yaml
image: ghcr.io/nicholas-fedor/watchtower:latest
```

**2. Turn on Watchtower's update API.** Add these to the Watchtower project's environment, using a long random token:

```yaml
- WATCHTOWER_HTTP_API_UPDATE=true
- WATCHTOWER_HTTP_API_TOKEN=use-a-long-random-token
- WATCHTOWER_HTTP_API_PERIODIC_POLLS=true
```

and publish its API port on the NAS:

```yaml
ports:
  - "8080:8080"
```

`WATCHTOWER_HTTP_API_PERIODIC_POLLS=true` keeps Watchtower's normal schedule for your other containers.

**3. Give GitHub an HTTPS address for it.** GitHub's servers can't reach a `192.168.x.x` address. In DSM, go to **Control Panel > Login Portal > Advanced > Reverse Proxy** and add a rule from an HTTPS hostname (for example a free `yourname.synology.me` DDNS name with its Let's Encrypt certificate) to `http://localhost:8080`. Forward only that HTTPS port on your router. Watchtower refuses any request without the token.

**4. Add two GitHub secrets.** In this repository, go to **Settings > Secrets and variables > Actions > New repository secret**:

```text
AMW_WATCHTOWER_UPDATE_URL=https://yourname.synology.me/v1/update
AMW_WATCHTOWER_UPDATE_TOKEN=the-same-long-random-token
```

The workflow adds `?image=ghcr.io/rikkidavids/artwork-manager` itself, so the call can only update Artwork Manager.

**5. Make sure Artwork Manager is labelled for Watchtower.** It is by default (`com.centurylinklabs.watchtower.enable: "true"` in `docker-compose.yml`). Recreate the Artwork Manager project once if you installed it before that label existed.

**Check it works:** on GitHub, open **Actions**, then **Run workflow** on `main`. The last step should say "NAS update requested", and the app's header should show the new build within a minute.

Without steps 2-4, updates still happen automatically, just on Watchtower's regular schedule instead of instantly.

### Going back to an earlier version

Every build is also published with a `sha-` tag matching its commit (shown in GitHub's commit list). To pin one, set it in `.env` and recreate the project:

```text
AMW_IMAGE_TAG=sha-2c06a3f
```

Set `AMW_IMAGE_TAG=latest` (or remove the line) to go back to automatic updates. To stop automatic updates for Artwork Manager only, set `AMW_AUTO_UPDATE=false`.

### Updating by hand

From the NAS project folder, `./update_worker.sh` pulls the latest image, recreates the container and prints the build that's now running. In Synology Container Manager you can do the same by stopping the project, updating the image and starting it again.

## Verify

Open this from your Mac:

```text
http://YOUR-NAS-IP:8765/app/
```

Open the plain worker status at `http://YOUR-NAS-IP:8765/` without a browser UI check. You should see:

```text
worker_build: "5.70"
api: 5
```

Optional token-protected check:

```sh
python verify_worker.py http://YOUR-NAS-IP:8765 YOUR_TOKEN
```

## Mac App Settings

In Artwork Manager:

```text
Enable NAS worker: on
Worker URL: http://YOUR-NAS-IP:8765
API token: same as AMW_TOKEN
Mac path prefix: /Volumes/data/media/music
Worker path prefix: /music
```

## Security

Keep this worker on your LAN/VPN only. Do not expose port `8765` to the public internet.

If Synology cannot pull the image, check the GitHub package visibility for this repo and make sure the package is public.


## Moving to the new name

From build 5.67 the project is called **Artwork Manager**. After the GitHub repository is renamed to `artwork-manager`, new images are published as `ghcr.io/rikkidavids/artwork-manager`; the old `artwork-manager-nas-worker` image stops getting updates.

On the NAS, in Container Manager, open the project and edit its YAML:

```yaml
services:
  artwork-manager:
    image: ghcr.io/rikkidavids/artwork-manager:latest
    container_name: artwork-manager
```

Keep everything else (token, folders, ports) as it is, save, and let it rebuild. Your queue, history and backups live in the project's `data` and `backups` folders, so nothing is lost.
