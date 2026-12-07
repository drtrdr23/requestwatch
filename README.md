# RequestWatch

See what each person requested in Seerr and whether they (or anyone else) actually watched it, using Tautulli's watch history.

## Install on Unraid

The Docker image is built automatically by GitHub every time the code changes, so Unraid can
update it like any other app.

1. Copy `my-requestwatch.xml` to the flash share at `config/plugins/dockerMan/templates-user/`.
2. Docker tab → **Add Container** → Template → **requestwatch**.
3. Fill in your Seerr and Tautulli API keys → **Apply**.
4. Open `http://YOUR-SERVER-IP:5065`.

Settings and nudge history are kept in `/mnt/user/appdata/requestwatch/data`, so updates never lose them.

### Updates

- Manual: Docker tab → **Check for Updates** → **apply update** on requestwatch.
- Automatic: install **Auto Update Applications** from the Apps tab and turn it on for requestwatch.
- The version number (for example `v1.1.0`) is shown at the top of the page, so you can see an update landed.

### Going back to an older version

Every version is kept as its own image, for example `ghcr.io/drtrdr23/requestwatch:1.0.0`. Two ways to go back:

- On GitHub: **Actions** → **Roll back to a version** → **Run workflow**, type the version (e.g. `1.0.0`).
  Then on Unraid: Docker tab → **Check for Updates** → **apply update**.
- On Unraid only: edit the container and change the Repository from `:latest` to the version you want,
  e.g. `ghcr.io/drtrdr23/requestwatch:1.0.0`. It stays on that version until you change it back.

Your settings and nudge history are not touched either way.

### Build it yourself instead

```
docker compose up -d --build     # change "image:" to "build: ." in docker-compose.yml first
```

## How it decides "watched"

- **Movies:** a user watched it if any play reached ≥ `WATCHED_PERCENT` (default 85%) or Tautulli marked it watched.
- **TV:** shows how many episodes each person finished. The requester counts as having watched it if they finished at least 1 episode.
- The requester is matched to a Plex user by Plex account ID first, then by username/display name.
- If Plex re-added an item (new rating key), it falls back to matching by title in Tautulli history.

## Email nudges

Emails people about things they requested that have been ready for a while and that they haven't watched.

1. Set **Email nudges enabled** = `true`. Leave **Practice mode** = `true` at first.
2. Mail server: if Seerr already sends emails, leave **SMTP host** empty and it reuses Seerr's settings.
   Otherwise, for Gmail: host `smtp.gmail.com`, port `587`, user = your Gmail, password = a
   Gmail **App Password** (Google Account → Security → 2-Step Verification → App passwords).
3. Put your own name in **Never nudge** so you don't email yourself.
4. Open the page and tap **✉ Test email** to send yourself a sample.
5. Check the **Due for a nudge** filter to see who would get emailed. When it looks right, set
   **Practice mode** = `false`.

Rules: only titles ready ≥ 14 days that the requester hasn't finished. One email per person per week
(all their titles grouped together), max 2 nudges per title, 14 days apart, sent at 6pm. Each person's
email is taken from their Seerr/Plex account. Nudge history is kept in `data/nudges.json`.

## Cleanup list (read-only)

Add your Radarr and Sonarr URLs and API keys to see file sizes. The **Cleanup candidates** filter shows
titles nobody has finished within `CLEANUP_AFTER_DAYS` (60) of being ready, plus how much space they use.
Sort by **Biggest size** to find the big ones.

RequestWatch only ever *reads* from Radarr/Sonarr (GET requests). It has no code that deletes,
changes or unmonitors anything. You do any removing yourself in Radarr/Sonarr.

**Last call:** on a cleanup candidate, the ⏳ Last call button emails the requester that the title
may be removed after a date (`LAST_CALL_DAYS`, default 7, from now) unless they watch it. The card then shows
"Last call sent · until <date>", and after that date "OK to remove". Nothing happens automatically.

## Login

Set **Page password** (`APP_PASSWORD`) to require a password. You stay logged in for 30 days per browser.

## Settings

Tap **⚙ Settings** in the app to change nudge rules, email server, cleanup days and connections.
Anything you change there is saved in `data/settings.json` and overrides the container variables below.
Each changed setting shows a **Reset** link to go back to the container's value. Passwords and API keys
are never shown again after saving; leave the box blank to keep the current one.

The page password (`APP_PASSWORD`) can only be changed in the container settings, so you can't lock yourself out.


| Variable | Default | |
|---|---|---|
| `SEERR_URL` | `http://seerr:5055` | |
| `SEERR_API_KEY` | | required |
| `TAUTULLI_URL` | `http://tautulli:8181` | |
| `TAUTULLI_API_KEY` | | required |
| `WATCHED_PERCENT` | `85` | % that counts as watched |
| `REFRESH_MINUTES` | `30` | auto-refresh interval (button refreshes now) |
| `PORT` | `5060` | port inside the container (mapped to 5065 on the server) |

If you leave `APP_PASSWORD` empty there is no login, so keep the page on your LAN or put it behind your reverse proxy with auth.
