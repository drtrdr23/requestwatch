#!/usr/bin/env python3
"""
RequestWatch - see who requested what in Seerr and whether anyone actually watched it (via Tautulli).
Pure Python standard library - no pip installs needed.

Env vars:
  SEERR_URL          e.g. http://seerr:5055
  SEERR_API_KEY      Seerr > Settings > General > API Key
  TAUTULLI_URL       e.g. http://tautulli:8181
  TAUTULLI_API_KEY   Tautulli > Settings > Web Interface > API Key
  WATCHED_PERCENT    % progress that counts as "watched" (default 85)
  REFRESH_MINUTES    how often to re-pull data (default 30)
  PORT               web port (default 5060)

Email nudges (optional):
  NUDGE_ENABLED      true/false (default false)
  NUDGE_DRY_RUN      true = only show who WOULD be emailed, send nothing (default true)
  NUDGE_AFTER_DAYS   days an item must be ready & unwatched before nudging (default 14)
  NUDGE_REPEAT_DAYS  days before a 2nd reminder for the same title (default 14)
  NUDGE_MAX          max nudges per title (default 2)
  NUDGE_EVERY_DAYS   max one email per person per this many days (default 7)
  NUDGE_HOUR         local hour (0-23) to send emails (default 18 = 6pm, needs TZ set)
  NUDGE_SKIP         comma-separated names/emails never to nudge (e.g. yourself)
  NUDGE_FROM_NAME    sender name shown in the email (default "Plex Server")
  NUDGE_SIGNOFF      line at the end of the email
  SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/SMTP_FROM
                     mail server. If SMTP_HOST is empty, Seerr's email settings are reused.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ.get("TZ", "UTC"))
except Exception:
    LOCAL_TZ = None

SEERR_URL = os.environ.get("SEERR_URL", "http://seerr:5055").rstrip("/")
SEERR_API_KEY = os.environ.get("SEERR_API_KEY", "")
TAUTULLI_URL = os.environ.get("TAUTULLI_URL", "http://tautulli:8181").rstrip("/")
TAUTULLI_API_KEY = os.environ.get("TAUTULLI_API_KEY", "")
WATCHED_PERCENT = int(os.environ.get("WATCHED_PERCENT", "85"))
REFRESH_MINUTES = max(1, int(os.environ.get("REFRESH_MINUTES", "30")))
PORT = int(os.environ.get("PORT", "5060"))
APP_VERSION = os.environ.get("APP_VERSION", "dev")[:12]


def env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


NUDGE_ENABLED = env_bool("NUDGE_ENABLED", False)
NUDGE_DRY_RUN = env_bool("NUDGE_DRY_RUN", True)
NUDGE_AFTER_DAYS = int(os.environ.get("NUDGE_AFTER_DAYS", "14"))
NUDGE_REPEAT_DAYS = int(os.environ.get("NUDGE_REPEAT_DAYS", "14"))
NUDGE_MAX = int(os.environ.get("NUDGE_MAX", "2"))
NUDGE_EVERY_DAYS = int(os.environ.get("NUDGE_EVERY_DAYS", "7"))
NUDGE_HOUR = int(os.environ.get("NUDGE_HOUR", "18"))
NUDGE_SKIP = {re.sub(r"[^a-z0-9]", "", s.lower()) for s in os.environ.get("NUDGE_SKIP", "").split(",") if s.strip()}
NUDGE_FROM_NAME = os.environ.get("NUDGE_FROM_NAME", "Plex Server")
NUDGE_SIGNOFF = os.environ.get("NUDGE_SIGNOFF", "Watch them or let me know if I can delete them!")
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
NUDGE_FILE = os.path.join(DATA_DIR, "nudges.json")
NUDGE_LOCK = threading.Lock()
RADARR_URL = os.environ.get("RADARR_URL", "").rstrip("/")
RADARR_API_KEY = os.environ.get("RADARR_API_KEY", "")
SONARR_URL = os.environ.get("SONARR_URL", "").rstrip("/")
SONARR_API_KEY = os.environ.get("SONARR_API_KEY", "")
CLEANUP_AFTER_DAYS = int(os.environ.get("CLEANUP_AFTER_DAYS", "60"))
LAST_CALL_DAYS = int(os.environ.get("LAST_CALL_DAYS", "7"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
REQ_EMAILS = {}  # request id -> requester email (kept server-side, never sent to the browser)
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "")
NUDGE_SKIP_TEXT = os.environ.get("NUDGE_SKIP", "")

# ---------------------------------------------------------------- in-app settings
# (key, type, label, section, extra). Values saved in the app override the container's variables.
SETTINGS_SCHEMA = [
    ("WATCHED_PERCENT", "int", "Counts as watched at (%)", "Watching", (1, 100)),
    ("REFRESH_MINUTES", "int", "Re-check Seerr/Tautulli every (minutes)", "Watching", (1, 1440)),
    ("NUDGE_ENABLED", "bool", "Email nudges on (allows the Nudge / Last call buttons)", "Email nudges", None),
    ("NUDGE_DRY_RUN", "bool", "Practice mode: don't send automatic emails (buttons still work)", "Email nudges", None),
    ("NUDGE_AFTER_DAYS", "int", "Nudge when ready & unwatched for (days)", "Email nudges", (1, 365)),
    ("NUDGE_REPEAT_DAYS", "int", "Wait before a 2nd reminder (days)", "Email nudges", (1, 365)),
    ("NUDGE_MAX", "int", "Max nudges per title", "Email nudges", (1, 10)),
    ("NUDGE_EVERY_DAYS", "int", "Max one email per person every (days)", "Email nudges", (1, 90)),
    ("NUDGE_HOUR", "int", "Send automatic emails at hour (0-23)", "Email nudges", (0, 23)),
    ("NUDGE_SKIP_TEXT", "str", "Never email these people (names or emails, comma separated)", "Email nudges", None),
    ("NUDGE_FROM_NAME", "str", "Sender name", "Email nudges", None),
    ("NUDGE_SIGNOFF", "str", "Last line of nudge emails", "Email nudges", None),
    ("CLEANUP_AFTER_DAYS", "int", "Cleanup candidate when nobody watched it for (days)", "Cleanup", (1, 3650)),
    ("LAST_CALL_DAYS", "int", "Last call gives people (days) to watch", "Cleanup", (1, 90)),
    ("SMTP_HOST", "str", "SMTP server (leave empty to use Seerr's email settings)", "Email server", None),
    ("SMTP_PORT", "int", "SMTP port", "Email server", (1, 65535)),
    ("SMTP_USER", "str", "SMTP username / email", "Email server", None),
    ("SMTP_PASS", "secret", "SMTP password (Gmail: App Password)", "Email server", None),
    ("SMTP_FROM", "str", "Send from address (empty = username)", "Email server", None),
    ("SEERR_URL", "url", "Seerr URL", "Connections", None),
    ("SEERR_API_KEY", "secret", "Seerr API key", "Connections", None),
    ("TAUTULLI_URL", "url", "Tautulli URL", "Connections", None),
    ("TAUTULLI_API_KEY", "secret", "Tautulli API key", "Connections", None),
    ("RADARR_URL", "url", "Radarr URL (read-only, for sizes)", "Connections", None),
    ("RADARR_API_KEY", "secret", "Radarr API key", "Connections", None),
    ("SONARR_URL", "url", "Sonarr URL (read-only, for sizes)", "Connections", None),
    ("SONARR_API_KEY", "secret", "Sonarr API key", "Connections", None),
]
# Friendlier names and help text for the settings page: key -> (label, description)
SETTINGS_HELP = {
    "WATCHED_PERCENT": ("Watched Threshold (%)", "How much of a movie or episode has to be played to count as watched"),
    "REFRESH_MINUTES": ("Refresh Interval", "Minutes between re-checking Seerr and Tautulli"),
    "NUDGE_ENABLED": ("Enable Email Nudges", "Turns on the Nudge and Last call buttons"),
    "NUDGE_DRY_RUN": ("Practice Mode", "Don't send automatic emails. The buttons still send."),
    "NUDGE_AFTER_DAYS": ("Nudge After", "Days a title must be ready and unwatched before a nudge"),
    "NUDGE_REPEAT_DAYS": ("Reminder Gap", "Days to wait before a second reminder"),
    "NUDGE_MAX": ("Max Nudges per Title", "How many times one title can be nudged"),
    "NUDGE_EVERY_DAYS": ("Email Frequency Limit", "At most one email per person every this many days"),
    "NUDGE_HOUR": ("Send Hour", "Hour of the day (0-23) that automatic emails go out"),
    "NUDGE_SKIP_TEXT": ("Never Email", "Names or emails to skip, separated by commas"),
    "NUDGE_FROM_NAME": ("Sender Name", "Name people see the email is from"),
    "NUDGE_SIGNOFF": ("Sign-off Line", "Last line of nudge emails"),
    "CLEANUP_AFTER_DAYS": ("Cleanup After", "Days nobody has watched a title before it becomes a cleanup candidate"),
    "LAST_CALL_DAYS": ("Last Call Length", "Days people get to watch after a last-call email"),
    "SMTP_HOST": ("SMTP Host", "Leave empty to use Seerr's email settings"),
    "SMTP_PORT": ("SMTP Port", ""),
    "SMTP_USER": ("SMTP Username", "Usually your email address"),
    "SMTP_PASS": ("SMTP Password", "For Gmail use an App Password, not your normal password"),
    "SMTP_FROM": ("Sender Address", "Leave empty to use the username"),
    "SEERR_URL": ("Seerr URL", "Use the container name if on the same Docker network"),
    "SEERR_API_KEY": ("Seerr API Key", "Seerr > Settings > General > API Key"),
    "TAUTULLI_URL": ("Tautulli URL", "Use the container name if on the same Docker network"),
    "TAUTULLI_API_KEY": ("Tautulli API Key", "Tautulli > Settings > Web Interface > API Key"),
    "RADARR_URL": ("Radarr URL", "Optional and read-only, used for file sizes"),
    "RADARR_API_KEY": ("Radarr API Key", "Radarr > Settings > General > API Key"),
    "SONARR_URL": ("Sonarr URL", "Optional and read-only, used for file sizes"),
    "SONARR_API_KEY": ("Sonarr API Key", "Sonarr > Settings > General > API Key"),
}
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
SETTINGS_DEFAULTS = {k: globals()[k] for k, *_ in SETTINGS_SCHEMA}  # from container variables
SETTINGS_LOCK = threading.Lock()


def clean_setting(key, typ, extra, value):
    if typ == "bool":
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if typ == "int":
        v = int(str(value).strip())
        lo, hi = extra
        if not lo <= v <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return v
    v = str(value).strip()
    if typ == "url":
        v = v.rstrip("/")
        if v and not re.match(r"^https?://", v):
            raise ValueError("must start with http:// or https://")
    return v


def apply_settings(overrides):
    g = globals()
    for key, typ, _, _, extra in SETTINGS_SCHEMA:
        val = overrides.get(key, SETTINGS_DEFAULTS[key])
        try:
            g[key] = clean_setting(key, typ, extra, val)
        except (ValueError, TypeError):
            g[key] = SETTINGS_DEFAULTS[key]
    g["NUDGE_SKIP"] = {re.sub(r"[^a-z0-9]", "", x.lower()) for x in NUDGE_SKIP_TEXT.split(",") if x.strip()}


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def settings_view():
    saved = load_settings()
    out = []
    for key, typ, label, section, extra in SETTINGS_SCHEMA:
        cur = globals()[key]
        label, desc = SETTINGS_HELP.get(key, (label, ""))
        item = {"key": key, "type": typ, "label": label, "desc": desc, "section": section,
                "overridden": key in saved, "min": extra[0] if extra else None, "max": extra[1] if extra else None}
        if typ == "secret":
            item["is_set"] = bool(cur)
            item["value"] = ""
        else:
            item["value"] = cur
            item["default"] = SETTINGS_DEFAULTS[key]
        out.append(item)
    return out


def save_settings(changes, reset=()):
    schema = {k: (t, e) for k, t, _, _, e in SETTINGS_SCHEMA}
    errors = {}
    with SETTINGS_LOCK:
        saved = load_settings()
        for key in reset:
            saved.pop(key, None)
        for key, val in changes.items():
            if key not in schema:
                continue
            typ, extra = schema[key]
            if typ == "secret" and val == "":
                continue  # empty secret box = keep the current one
            try:
                v = clean_setting(key, typ, extra, val)
            except (ValueError, TypeError) as e:
                errors[key] = str(e) or "invalid value"
                continue
            if v == SETTINGS_DEFAULTS[key]:
                saved.pop(key, None)
            else:
                saved[key] = v
        if errors:
            return errors
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(saved, f, indent=1)
        os.replace(tmp, SETTINGS_FILE)
        apply_settings(saved)
    log.info("Settings saved (%d custom value(s))", len(saved))
    return {}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("requestwatch")

STATE = {"data": None, "refreshing": False, "error": None}
STATE_LOCK = threading.Lock()
REFRESH_EVENT = threading.Event()
DETAILS_CACHE = {}


# ---------------------------------------------------------------- API helpers
def http_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def seerr(path, **params):
    q = urllib.parse.urlencode(params)
    return http_json(f"{SEERR_URL}/api/v1{path}" + (f"?{q}" if q else ""), {"X-Api-Key": SEERR_API_KEY})


def tautulli(cmd, **params):
    params.update(apikey=TAUTULLI_API_KEY, cmd=cmd)
    d = http_json(f"{TAUTULLI_URL}/api/v2?{urllib.parse.urlencode(params)}", timeout=60)
    resp = d.get("response", {})
    if resp.get("result") != "success":
        raise RuntimeError(f"Tautulli {cmd}: {resp.get('message')}")
    return resp.get("data") or {}


def arr_get(base, key, path):
    """READ-ONLY: only ever sends GET requests to Radarr/Sonarr. RequestWatch never changes or deletes media."""
    req = urllib.request.Request(f"{base}/api/v3{path}", method="GET",
                                 headers={"Accept": "application/json", "X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def arr_sizes(errors):
    sizes = {}
    if RADARR_URL and RADARR_API_KEY:
        try:
            for m in arr_get(RADARR_URL, RADARR_API_KEY, "/movie"):
                if m.get("tmdbId"):
                    sizes[("movie", "tmdb", m["tmdbId"])] = m.get("sizeOnDisk") or 0
        except Exception as e:
            errors.append(f"Radarr: {e}")
    if SONARR_URL and SONARR_API_KEY:
        try:
            for sr in arr_get(SONARR_URL, SONARR_API_KEY, "/series"):
                size = (sr.get("statistics") or {}).get("sizeOnDisk") or sr.get("sizeOnDisk") or 0
                if sr.get("tvdbId"):
                    sizes[("tv", "tvdb", sr["tvdbId"])] = size
                if sr.get("tmdbId"):
                    sizes[("tv", "tmdb", sr["tmdbId"])] = size
        except Exception as e:
            errors.append(f"Sonarr: {e}")
    return sizes


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# ---------------------------------------------------------------- data gathering
def all_requests():
    out, skip = [], 0
    while True:
        d = seerr("/request", take=100, skip=skip, filter="all", sort="added")
        res = d.get("results", [])
        out += res
        skip += len(res)
        total = d.get("pageInfo", {}).get("results", len(out))
        if not res or skip >= total:
            return out


def details(mtype, tmdb_id):
    key = (mtype, tmdb_id)
    if key not in DETAILS_CACHE:
        d = seerr(f"/{mtype}/{tmdb_id}")
        date = d.get("releaseDate") or d.get("firstAirDate") or ""
        DETAILS_CACHE[key] = {
            "title": d.get("title") or d.get("name") or f"TMDB {tmdb_id}",
            "year": date[:4],
            "poster": d.get("posterPath"),
            "episodes": d.get("numberOfEpisodes"),
        }
    return DETAILS_CACHE[key]


def history_rows(movie, media, title, year):
    rows = []
    keys = {k for k in (media.get("ratingKey"), media.get("ratingKey4k")) if k}
    param = "rating_key" if movie else "grandparent_rating_key"
    for k in keys:
        rows += tautulli("get_history", **{param: k}, length=10000).get("data", [])
    if not rows and title:
        # Fallback: Plex rating keys change if an item is re-added, so match by title instead.
        cand = tautulli("get_history", search=title, media_type="movie" if movie else "episode",
                        length=10000).get("data", [])
        for r in cand:
            t = r.get("title") if movie else r.get("grandparent_title")
            if norm(t) == norm(title) and (not movie or not year or str(r.get("year") or "") in ("", year)):
                rows.append(r)
    seen, out = set(), []
    for r in rows:
        rid = r.get("id") or r.get("row_id") or (r.get("date"), r.get("user_id"), r.get("rating_key"))
        if rid not in seen:
            seen.add(rid)
            out.append(r)
    return out


def summarize_watchers(rows, movie):
    w = {}
    for r in rows:
        uid = str(r.get("user_id") or r.get("user") or "?")
        pct = int(float(r.get("percent_complete") or 0))
        done = pct >= WATCHED_PERCENT or r.get("watched_status") == 1
        u = w.setdefault(uid, {"user_id": uid, "username": r.get("user") or "",
                               "name": r.get("friendly_name") or r.get("user") or "Unknown",
                               "best_pct": 0, "finished": False, "eps_started": set(),
                               "eps_done": set(), "last": 0})
        u["best_pct"] = max(u["best_pct"], pct)
        u["last"] = max(u["last"], int(r.get("date") or 0))
        if movie:
            u["finished"] = u["finished"] or done
        else:
            ep = r.get("rating_key") or (r.get("parent_media_index"), r.get("media_index"))
            u["eps_started"].add(ep)
            if done:
                u["eps_done"].add(ep)
                u["finished"] = True
    out = []
    for u in w.values():
        out.append({"user_id": u["user_id"], "username": u["username"], "name": u["name"],
                    "best_pct": u["best_pct"], "finished": u["finished"],
                    "eps_started": len(u["eps_started"]), "eps_done": len(u["eps_done"]),
                    "last": u["last"]})
    return sorted(out, key=lambda x: -x["last"])


def is_requester(watcher, rb):
    if rb.get("plexId") and str(rb["plexId"]) == watcher["user_id"]:
        return True
    names = {norm(rb.get(k)) for k in ("plexUsername", "username", "email", "displayName") if rb.get(k)}
    return bool(names & {norm(watcher["username"]), norm(watcher["name"])} - {""})


def requester_name(rb):
    return rb.get("displayName") or rb.get("plexUsername") or rb.get("username") or rb.get("email") or "Unknown"


def build():
    reqs = [r for r in all_requests() if r.get("status") != 3]  # skip declined
    log.info("Got %d requests from Seerr", len(reqs))
    errors, missing = [], []

    def one(r):
        media = r.get("media") or {}
        mtype = r.get("type") or media.get("mediaType") or "movie"
        movie = mtype == "movie"
        tmdb = media.get("tmdbId")
        try:
            det = details(mtype, tmdb) if tmdb else {"title": "Unknown", "year": "", "poster": None}
        except Exception:
            try:
                time.sleep(1)
                det = details(mtype, tmdb)
            except Exception:
                det = {"title": f"Unknown title (TMDB {tmdb})", "year": "", "poster": None}
                missing.append(f"{mtype} {tmdb}")
        available = media.get("status") in (4, 5) or bool(media.get("ratingKey") or media.get("ratingKey4k"))
        watchers = []
        if available:
            try:
                watchers = summarize_watchers(history_rows(movie, media, det["title"], det["year"]), movie)
            except Exception as e:
                errors.append(f"History for {det['title']}: {e}")
        rb = r.get("requestedBy") or {}
        for w in watchers:
            w["is_requester"] = is_requester(w, rb)
        if rb.get("email"):
            REQ_EMAILS[r.get("id")] = rb["email"]
        ready_at = media.get("mediaAddedAt") or (media.get("updatedAt") if available else None)
        req_w = next((w for w in watchers if w["is_requester"]), None)
        others = [w for w in watchers if not w["is_requester"]]
        if not available:
            cat = "pending"
        elif req_w and req_w["finished"]:
            cat = "requester_watched"
        elif any(w["finished"] for w in others):
            cat = "others_only"
        elif watchers:
            cat = "started"
        else:
            cat = "nobody"
        return {
            "id": r.get("id"), "tmdb": tmdb, "tvdb": media.get("tvdbId"), "size": None,
            "cleanup": False, "last_call_until": None, "times_requested": 1, "type": "movie" if movie else "tv", "title": det["title"], "year": det["year"],
            "poster": f"https://image.tmdb.org/t/p/w154{det['poster']}" if det.get("poster") else None,
            "total_eps": det.get("episodes"), "seasons": [s.get("seasonNumber") for s in r.get("seasons") or []],
            "requested_at": r.get("createdAt"), "requester": requester_name(rb),
            "requester_id": str(rb.get("id")), "available": available, "category": cat,
            "ready_at": ready_at, "days_ready": days_since(ready_at) if available else None,
            "nudges": 0, "nudge_due": False,
            "requester_watch": req_w, "watchers": watchers,
            "seerr_link": f"{SEERR_URL}/{'movie' if movie else 'tv'}/{tmdb}" if tmdb else None,
        }

    with ThreadPoolExecutor(8) as ex:
        raw = list(ex.map(one, reqs))

    # Merge repeat requests of the same title by the same person (re-requests, 4K + regular, etc.)
    merged = {}
    for it in sorted(raw, key=lambda i: i["id"] or 0):
        key = (it["requester_id"], it["type"], it["tmdb"]) if it["tmdb"] else ("id", it["id"])
        if key not in merged:
            merged[key] = it  # keep the oldest request: its id stays stable for nudge history
            continue
        m = merged[key]
        m["times_requested"] += 1
        m["seasons"] = sorted(set(m["seasons"]) | set(it["seasons"]))
        if it["available"] and not m["available"]:
            for k in ("available", "category", "ready_at", "days_ready", "requester_watch", "watchers"):
                m[k] = it[k]
    items = list(merged.values())
    sizes = arr_sizes(errors)
    for it in items:
        it["can_email"] = bool(REQ_EMAILS.get(it["id"]))
        if sizes:
            sz = sizes.get((it["type"], "tmdb", it["tmdb"]))
            if sz is None and it["tvdb"]:
                sz = sizes.get((it["type"], "tvdb", it["tvdb"]))
            it["size"] = sz
        nobody_finished = not any(w["finished"] for w in it["watchers"])
        it["cleanup"] = bool(it["available"] and nobody_finished and (it["days_ready"] or 0) >= CLEANUP_AFTER_DAYS)

    users = {}
    for it in items:
        u = users.setdefault(it["requester_id"], {"id": it["requester_id"], "name": it["requester"],
                                                   "requested": 0, "available": 0, "watched_self": 0,
                                                   "watched_any": 0, "nobody": 0, "unwatched_bytes": 0,
                                                   "cleanup": 0, "cleanup_bytes": 0})
        u["requested"] += 1
        if it["available"]:
            u["available"] += 1
            if it["category"] == "requester_watched":
                u["watched_self"] += 1
            if any(w["finished"] for w in it["watchers"]):
                u["watched_any"] += 1
            if it["category"] in ("nobody", "started"):
                u["nobody"] += 1
                u["unwatched_bytes"] += it["size"] or 0
            if it["cleanup"]:
                u["cleanup"] += 1
                u["cleanup_bytes"] += it["size"] or 0
    return {"generated_at": int(time.time()), "watched_percent": WATCHED_PERCENT, "version": APP_VERSION,
            "has_sizes": bool(sizes), "cleanup_after_days": CLEANUP_AFTER_DAYS, "last_call_days": LAST_CALL_DAYS,
            "login": bool(APP_PASSWORD),
            "users": sorted(users.values(), key=lambda u: -u["requested"]),
            "items": sorted(items, key=lambda i: i["requested_at"] or "", reverse=True),
            "errors": errors[:50], "missing_titles": missing}


# ---------------------------------------------------------------- email nudges
def days_since(iso):
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int((datetime.now(timezone.utc) - t).total_seconds() // 86400)
    except ValueError:
        return None


def load_nudges():
    try:
        with open(NUDGE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"items": {}, "people": {}}


def save_nudges(n):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = NUDGE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(n, f, indent=1)
    os.replace(tmp, NUDGE_FILE)


def smtp_settings():
    if SMTP_HOST:
        return {"host": SMTP_HOST, "port": SMTP_PORT, "user": SMTP_USER, "password": SMTP_PASS,
                "from": SMTP_FROM or SMTP_USER}
    o = (seerr("/settings/notifications/email") or {}).get("options") or {}
    if not o.get("smtpHost"):
        raise RuntimeError("No SMTP settings: set SMTP_HOST etc., or set up email in Seerr")
    return {"host": o["smtpHost"], "port": int(o.get("smtpPort") or 587), "user": o.get("authUser") or "",
            "password": o.get("authPass") or "", "from": o.get("emailFrom") or o.get("authUser")}


def send_email(to, subject, text, html):
    s = smtp_settings()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, formataddr((NUDGE_FROM_NAME, s["from"])), to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    ctx = ssl.create_default_context()
    if s["port"] == 465:
        server = smtplib.SMTP_SSL(s["host"], s["port"], context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(s["host"], s["port"], timeout=30)
        server.ehlo()
        if server.has_extn("starttls"):
            server.starttls(context=ctx)
            server.ehlo()
    with server:
        if s["user"]:
            server.login(s["user"], s["password"])
        server.send_message(msg)


def fmt_date(ts):
    d = datetime.fromtimestamp(ts, LOCAL_TZ) if LOCAL_TZ else datetime.fromtimestamp(ts)
    return f"{d:%A}, {d:%b} {d.day}"


def last_call_email(name, items, until):
    first = name.split()[0] if name else "there"
    when = fmt_date(until)
    lines = [f"- {i['title']}" + (f" ({i['year']})" if i["year"] else "") for i in items]
    intro = (f"These titles you requested haven't been watched yet and may be removed from Plex after "
             f"{when} to free up space:")
    outro = "If you still want any of them, start watching before then or just let me know and I'll keep them."
    text = f"Hey {first},\n\n{intro}\n\n" + "\n".join(lines) + f"\n\n{outro}\n"
    rows = "".join(
        f'<tr><td style="padding:6px 12px 6px 0">{"<img src=" + chr(34) + escape(i["poster"]) + chr(34) + " width=60 style=border-radius:6px>" if i["poster"] else ""}</td>'
        f'<td style="padding:6px 0"><b>{escape(i["title"])}</b> {escape(i["year"] or "")}<br>'
        f'<span style="color:#888">{"TV show" if i["type"] == "tv" else "Movie"} · ready for {i["days_ready"]} days</span></td></tr>'
        for i in items)
    html = (f'<div style="font-family:system-ui,Arial,sans-serif;font-size:15px;color:#222;max-width:520px">'
            f'<p>Hey {escape(first)},</p><p>{escape(intro)}</p><table>{rows}</table>'
            f'<p><b>{escape(outro)}</b></p></div>')
    n = len(items)
    subject = (f"⏳ Last call: {items[0]['title']} may leave Plex after {when}" if n == 1
               else f"⏳ Last call: {n} of your requests may leave Plex after {when}")
    return subject, text, html


def nudge_email(name, items):
    first = name.split()[0] if name else "there"
    lines = [f"- {i['title']}" + (f" ({i['year']})" if i["year"] else "") + f" - ready for {i['days_ready']} days"
             for i in items]
    text = f"Hey {first},\n\nYou requested these and they're ready to watch on Plex:\n\n" + "\n".join(lines) + \
           f"\n\n{NUDGE_SIGNOFF}\n"
    rows = "".join(
        f'<tr><td style="padding:6px 12px 6px 0">{"<img src=" + chr(34) + escape(i["poster"]) + chr(34) + " width=60 style=border-radius:6px>" if i["poster"] else ""}</td>'
        f'<td style="padding:6px 0"><b>{escape(i["title"])}</b> {escape(i["year"] or "")}<br>'
        f'<span style="color:#888">{"TV show" if i["type"] == "tv" else "Movie"} · ready for {i["days_ready"]} days</span></td></tr>'
        for i in items)
    html = (f'<div style="font-family:system-ui,Arial,sans-serif;font-size:15px;color:#222;max-width:520px">'
            f'<p>Hey {escape(first)},</p><p>You requested these and they\'re ready to watch on Plex 🍿</p>'
            f'<table>{rows}</table><p>{escape(NUDGE_SIGNOFF)}</p></div>')
    n = len(items)
    subject = f"🍿 {items[0]['title']} is ready to watch" if n == 1 else f"🍿 {n} of your requests are ready to watch"
    return subject, text, html


def local_hour():
    now = datetime.now(LOCAL_TZ) if LOCAL_TZ else datetime.now()
    return now.hour


def manual_nudge(ids, kind="nudge"):
    """Email the requester(s) about specific titles right now (button on the page).
    kind="nudge": friendly reminder. kind="lastcall": warning that the titles may be removed after a date.
    Nothing is ever deleted by this app - the date is only a heads-up for the person."""
    with STATE_LOCK:
        data = STATE["data"]
    if not data:
        raise RuntimeError("no data loaded yet")
    wanted = {int(i) for i in ids}
    groups = {}
    for it in data["items"]:
        email = REQ_EMAILS.get(it["id"])
        if it["id"] in wanted and it["available"] and email:
            groups.setdefault(email.lower(), (email, it["requester"], []))[2].append(it)
    if not groups:
        raise RuntimeError("nothing to send (title not available, or no email on that account)")
    sent, errors, now = [], [], time.time()
    with NUDGE_LOCK:
        store = load_nudges()
        for key, (email, name, items) in groups.items():
            try:
                items = [dict(i, days_ready=i["days_ready"] or 0) for i in items]
                if kind == "lastcall":
                    until = now + LAST_CALL_DAYS * 86400
                    send_email(email, *last_call_email(name, items, until))
                    log.info("Last-call email to %s about %d title(s)", name, len(items))
                    for it in items:
                        store.setdefault("lastcall", {})[str(it["id"])] = {"sent": now, "until": until}
                else:
                    send_email(email, *nudge_email(name, items))
                    log.info("Manual nudge to %s about %d title(s)", name, len(items))
                    store["people"][key] = now
                    for it in items:
                        rec = store["items"].setdefault(str(it["id"]), {"count": 0})
                        rec["count"] += 1
                        rec["last"] = now
                sent.append({"name": name, "count": len(items)})
            except Exception as e:
                errors.append(f"{name}: {e}")
        save_nudges(store)
        with STATE_LOCK:
            for it in data["items"]:
                rec = store["items"].get(str(it["id"]))
                if rec:
                    it["nudges"] = rec["count"]
                lc = store.get("lastcall", {}).get(str(it["id"]))
                if lc:
                    it["last_call_until"] = lc["until"]
                if it["id"] in wanted and kind == "nudge":
                    it["nudge_due"] = False
    return {"ok": bool(sent), "sent": sent, "errors": errors,
            "nudges": {str(k): v["count"] for k, v in store["items"].items()},
            "lastcall": {str(k): v["until"] for k, v in store.get("lastcall", {}).items()}}


def process_nudges(data):
    """Mark items due for a nudge; send emails if enabled, not dry-run, and it's the right hour."""
    with NUDGE_LOCK:
        _process_nudges(data)


def _process_nudges(data):
    store = load_nudges()
    now = time.time()
    day = 86400
    due_by_person = {}
    for it in data["items"]:
        lc = store.get("lastcall", {}).get(str(it["id"]))
        it["last_call_until"] = lc["until"] if lc else None
        rec = store["items"].get(str(it["id"]), {})
        it["nudges"] = rec.get("count", 0)
        req_w = it["requester_watch"]
        email = REQ_EMAILS.get(it["id"])
        if not it["available"] or (req_w and req_w["finished"]) or not email:
            continue
        if (it["days_ready"] or 0) < NUDGE_AFTER_DAYS:
            continue
        if {re.sub(r"[^a-z0-9]", "", s.lower()) for s in (it["requester"], email)} & NUDGE_SKIP:
            continue
        if rec.get("count", 0) >= NUDGE_MAX:
            continue
        if rec.get("count") and now - rec.get("last", 0) < NUDGE_REPEAT_DAYS * day:
            continue
        if now - store["people"].get(email.lower(), 0) < NUDGE_EVERY_DAYS * day:
            continue
        it["nudge_due"] = True
        due_by_person.setdefault(email.lower(), (email, it["requester"], []))[2].append(it)

    data["nudge"] = {"enabled": NUDGE_ENABLED, "dry_run": NUDGE_DRY_RUN, "hour": NUDGE_HOUR,
                     "after_days": NUDGE_AFTER_DAYS, "due_people": len(due_by_person),
                     "due_items": sum(len(v[2]) for v in due_by_person.values())}
    if not NUDGE_ENABLED or NUDGE_DRY_RUN or not due_by_person or local_hour() != NUDGE_HOUR:
        return
    for key, (email, name, items) in due_by_person.items():
        try:
            send_email(email, *nudge_email(name, items))
            log.info("Nudged %s about %d title(s)", name, len(items))
            store["people"][key] = now
            for it in items:
                rec = store["items"].setdefault(str(it["id"]), {"count": 0})
                rec["count"] += 1
                rec["last"] = now
                it["nudges"], it["nudge_due"] = rec["count"], False
        except Exception as e:
            log.error("Nudge to %s failed: %s", name, e)
            data["errors"].append(f"Email to {name} failed: {e}")
    save_nudges(store)


def refresher():
    while True:
        with STATE_LOCK:
            STATE["refreshing"] = True
        try:
            data = build()
            try:
                process_nudges(data)
            except Exception as e:
                log.exception("Nudge step failed")
                data["errors"].append(f"Nudges: {e}")
            with STATE_LOCK:
                STATE["data"], STATE["error"] = data, None
            log.info("Refresh done: %d items", len(data["items"]))
        except Exception as e:
            log.exception("Refresh failed")
            with STATE_LOCK:
                STATE["error"] = str(e)
        finally:
            with STATE_LOCK:
                STATE["refreshing"] = False
        REFRESH_EVENT.wait(REFRESH_MINUTES * 60)
        REFRESH_EVENT.clear()


# ---------------------------------------------------------------- web
PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RequestWatch</title>
<style>
:root{--bg:#111827;--card:#1f2937;--card2:#2b3648;--line:#374151;--text:#f3f4f6;--dim:#9ca3af;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;--acc:#6366f1;--acc2:#a855f7}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.4 Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
body:before{content:"";position:fixed;left:0;right:0;top:0;height:440px;background:linear-gradient(180deg,rgba(99,102,241,.26),rgba(17,24,39,0));pointer-events:none;z-index:-1}
header{position:sticky;top:0;z-index:5;background:rgba(17,24,39,.82);backdrop-filter:blur(10px);border-bottom:1px solid #37415199;padding:12px 20px;display:flex;align-items:center;gap:10px}
h1{font-size:21px;font-weight:800;letter-spacing:-.01em;margin:0;flex:1;display:flex;align-items:center;gap:10px}
h1 span{background:linear-gradient(90deg,#818cf8,#c084fc);-webkit-background-clip:text;background-clip:text;color:transparent}
.logo{width:30px;height:30px;border-radius:9px;flex:none;display:grid;place-items:center;background:linear-gradient(135deg,var(--acc2),var(--acc));box-shadow:0 4px 14px #6366f166}.logo svg{width:16px;height:16px}
button,select,input{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 12px;font:inherit}
button{cursor:pointer;transition:background .15s,border-color .15s}button:hover{background:var(--card2);border-color:#4b5563}
input:focus,select:focus,button:focus-visible{outline:2px solid var(--acc);outline-offset:1px}
main{max-width:1500px;margin:0 auto;padding:18px 20px 60px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px;margin:4px 0 12px}
.stat{position:relative;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px 13px 19px;cursor:pointer;overflow:hidden;transition:border-color .15s,transform .15s}
.stat:hover{border-color:#6b7280;transform:translateY(-2px)}.stat.on{border-color:var(--c);box-shadow:0 0 0 1px var(--c)}
.stat:before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--c)}
.stat .k{font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--dim)}
.stat .v{font-size:32px;font-weight:800;line-height:1.15;margin-top:4px;letter-spacing:-.02em}.stat .s{font-size:12px;color:var(--dim);margin-top:1px}
.pills{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 6px}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:500;padding:4px 11px;border-radius:999px;background:#ffffff0f;color:#d1d5db;border:1px solid transparent}
.pill svg{width:13px;height:13px}.dot{width:7px;height:7px;border-radius:50%;background:currentColor;animation:pu 1s infinite alternate}@keyframes pu{to{opacity:.3}}
h2.sec{font-size:20px;font-weight:700;margin:24px 0 12px;display:flex;align-items:baseline;gap:10px}h2.sec small{font-size:13px;font-weight:400;color:var(--dim)}
.users{display:grid;grid-template-columns:repeat(auto-fill,minmax(215px,1fr));gap:12px}
.u{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;cursor:pointer;transition:border-color .15s,transform .15s}
.u:hover{border-color:#6b7280;transform:translateY(-2px)}
.u.sel{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc);background:linear-gradient(180deg,#6366f12e,#6366f100 70%),var(--card)}
.uh{display:flex;align-items:center;gap:10px;margin-bottom:10px}.uh>div:last-child{min-width:0}
.av{width:40px;height:40px;border-radius:50%;flex:none;display:grid;place-items:center;font-weight:700;font-size:17px;color:#fff}
.uh b{display:block;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.uh span{font-size:12px;color:var(--dim)}
.u .r{display:flex;justify-content:space-between;font-size:13px;color:var(--dim);padding:1px 0}.u .r i{font-style:normal;font-weight:600;color:var(--text)}
.bar{height:6px;border-radius:3px;background:var(--line);margin-top:10px;overflow:hidden}.bar div{height:100%;border-radius:3px;background:linear-gradient(90deg,#16a34a,#4ade80)}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.chip{border-radius:999px;padding:6px 8px 6px 13px;font-size:13px;display:inline-flex;align-items:center;gap:8px}
.chip i{font-style:normal;font-size:11px;font-weight:700;background:#ffffff14;color:var(--dim);border-radius:999px;padding:1px 8px}
.chip.on,.chip.on:hover{background:var(--acc);border-color:var(--acc);color:#fff}.chip.on i{background:#ffffff33;color:#fff}
.item{display:flex;gap:14px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;transition:border-color .15s}.item:hover{border-color:#6b7280}
#list{display:grid;gap:10px}@media(min-width:1100px){#list{grid-template-columns:1fr 1fr}}
.item .act{display:flex;flex-direction:column;gap:6px}
.nb.lc{border-color:#f59e0b80;background:#f59e0b1f;color:#fcd34d}.nb.lc:hover{background:var(--warn);border-color:var(--warn);color:#111}
.sum{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:14px}
.sum b{color:var(--warn)}header button{white-space:nowrap}
#sp{position:fixed;inset:0;z-index:20;background:linear-gradient(180deg,rgba(99,102,241,.16),rgba(17,24,39,0) 360px),var(--bg);display:none;overflow:auto}
#sp.on{display:block}.sbox{max-width:1100px;margin:0 auto;padding:0 28px}
.stop{display:flex;align-items:flex-end;gap:14px;border-bottom:1px solid var(--line);padding-top:18px}
.stabs{display:flex;gap:30px;flex:1;overflow-x:auto;scrollbar-width:none}
.stab,.stab:hover{background:none;border:0;border-bottom:2px solid transparent;border-radius:0;padding:12px 1px;font-size:14px;font-weight:500;color:var(--dim);white-space:nowrap}
.stab:hover{color:var(--text);border-bottom-color:#6b7280}.stab.on,.stab.on:hover{color:#818cf8;border-bottom-color:#6366f1}.stab:focus-visible{outline-offset:-2px}
#sx{margin-bottom:8px;white-space:nowrap}
.ssec{display:none;padding:30px 0 6px}.ssec.on{display:block}
.ssec h3{font-size:24px;font-weight:700;margin:0}.ssec>p{color:var(--dim);font-size:14px;margin:4px 0 20px}
.f{display:grid;grid-template-columns:minmax(200px,300px) minmax(0,460px);gap:6px 28px;align-items:start;padding:11px 0}
.f .l label{display:block;font-size:14px;font-weight:600;color:#e5e7eb;padding-top:9px}.f.b .l label{padding-top:3px}
.f .l small{display:block;font-size:13px;line-height:1.35;color:var(--dim);margin-top:2px}
.f input[type=text],.f input[type=number],.f input[type=password]{width:100%;background:#374151;border-color:#6b7280;border-radius:6px;padding:9px 12px}
.f input[type=number]{max-width:130px}.f input::placeholder{color:#9ca3af}
.f input[type=checkbox]{appearance:none;-webkit-appearance:none;width:24px;height:24px;border-radius:6px;background:#fff;border:0;padding:0;margin:3px 0 0;cursor:pointer;display:grid;place-content:center}
.f input[type=checkbox]:checked{background:var(--acc)}
.f input[type=checkbox]:checked:after{content:"";width:6px;height:12px;border:solid #fff;border-width:0 2.5px 2.5px 0;transform:rotate(45deg) translate(-1px,-1px)}
.f .h{font-size:12px;color:var(--dim);margin-top:6px}.f .h a{color:#a5b4fc;cursor:pointer;margin-left:6px}.f .e{color:#fca5a5;font-size:12px;margin-top:6px}
.sfoot{display:flex;gap:10px;justify-content:flex-end;padding:18px 0 30px;margin-top:20px;border-top:1px solid var(--line)}
.sfoot .pri,.sfoot .pri:hover{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600;padding:9px 18px}.sfoot .pri:hover{filter:brightness(1.12)}
@media(max-width:700px){.sbox{padding:0 14px}.f{grid-template-columns:1fr;gap:2px}.f .l label{padding-top:0}.stabs{gap:20px}}
@media(max-width:600px){header{padding:10px 12px;gap:6px}h1{font-size:18px}header .lbl{display:none}header button{padding:7px 11px;font-size:16px}main{padding:12px 12px 50px}.stat .v{font-size:26px}}a.lo{color:var(--dim);font-size:13px;text-decoration:none;padding:7px 4px}
.po{position:relative;flex:none;width:76px;height:114px}
.po img,.ph{width:100%;height:100%;border-radius:8px;object-fit:cover;display:block;background:var(--line);box-shadow:0 4px 12px #0007}
.ph{display:grid;place-items:center;font-size:22px;font-weight:800;color:#ffffff59;background:linear-gradient(135deg,#4b5563,#1f2937)}
.ty{position:absolute;left:5px;top:5px;font-size:9px;font-weight:700;letter-spacing:.05em;padding:2px 7px;border-radius:999px;color:#fff;background:#2563eb;border:1px solid #93c5fd80}
.ty.tv{background:#9333ea;border-color:#d8b4fe80}
.body{min-width:0;flex:1}.t{font-weight:700;font-size:16px}.t small{color:var(--dim);font-weight:400;font-size:13px;margin-left:3px}
.sub{color:var(--dim);font-size:13px;margin:2px 0 7px}.sub b{color:#d1d5db;font-weight:600}
.badge{display:inline-flex;align-items:center;font-size:12px;font-weight:500;padding:3px 10px;border-radius:999px;margin:2px 5px 2px 0;border:1px solid var(--line)}
.ok{color:#86efac;background:#22c55e21;border-color:#22c55e59}.warn{color:#fcd34d;background:#f59e0b21;border-color:#f59e0b59}.bad{color:#fca5a5;background:#ef444421;border-color:#ef444459}.dim{color:var(--dim)}.badge.dim{background:#ffffff0a}
.w{display:inline-block;font-size:12px;background:#ffffff12;color:#e5e7eb;border-radius:6px;padding:2px 8px;margin:3px 5px 0 0}
.nb{display:inline-flex;align-items:center;justify-content:center;gap:7px;font-size:13px;font-weight:600;padding:8px 15px;border-radius:999px;border:1px solid #6366f199;background:#6366f126;color:#c7d2fe;white-space:nowrap;transition:background .15s,color .15s,transform .1s}
.nb:hover{background:var(--acc);border-color:var(--acc);color:#fff}.nb:active{transform:scale(.97)}.nb:disabled{opacity:.6;cursor:wait}
.nb svg{width:15px;height:15px;flex:none}.badge svg{width:12px;height:12px;vertical-align:-2px;margin-right:4px}
.u .nb{width:100%;margin-top:12px;background:var(--acc);border-color:var(--acc);color:#fff}.u .nb:hover{filter:brightness(1.15)}
.item .act{margin-left:auto;align-self:center;padding-left:8px}
@media(max-width:600px){.item{flex-wrap:wrap}.item .body{flex:1 1 60%}.item .act{width:100%;padding:8px 0 0}.item .act .nb{width:100%}}label.hp{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--dim);white-space:nowrap}
.empty{color:var(--dim);text-align:center;padding:40px}.err{background:#ef444422;border:1px solid var(--bad);padding:10px;border-radius:8px;margin-bottom:12px;font-size:13px}
</style></head><body>
<header><h1><i class="logo"><svg viewBox="0 0 24 24" fill="#fff"><path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.5-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/></svg></i><b>Request<span>Watch</span></b></h1><button id="te" style="display:none">✉<span class="lbl"> Test email</span></button><button id="rf">↻<span class="lbl"> Refresh</span></button><button id="st" title="Settings">⚙<span class="lbl"> Settings</span></button><a class="lo" id="lo" href="logout" style="display:none">Log out</a></header>
<main><div id="err"></div>
<div class="stats" id="stats"></div><div class="pills" id="meta"><span class="pill">Loading…</span></div>
<h2 class="sec">People <small id="uh"></small></h2>
<div class="users" id="users"></div>
<h2 class="sec">Requests <small id="rc"></small></h2>
<div class="filters" id="filters"></div>
<div class="filters"><select id="sort"><option value="new">Newest request</option><option value="ready">Oldest ready</option><option value="size">Biggest size</option></select><select id="type"><option value="">Movies + TV</option><option value="movie">Movies</option><option value="tv">TV</option></select>
<input id="q" placeholder="Search title…" style="flex:1;min-width:140px"><label class="hp"><input type="checkbox" id="hp"> Hide not available yet</label></div>
<div id="sum"></div><div id="list"></div></main>
<div id="sp"><div class="sbox"><div class="stop"><div class="stabs" id="stabs"></div><button id="sx">✕ Close</button></div>
<div id="sf">Loading…</div><div class="sfoot"><button id="sc">Cancel</button><button class="pri" id="ss">Save Changes</button></div></div></div>
<script>
const CATS={all:"All",requester_not:"Requester didn't watch",nobody:"Nobody watched",others_only:"Only others watched",requester_watched:"Requester watched",pending:"Not available yet",nudge:"Due for a nudge",cleanup:"Cleanup candidates"};
const fmtB=b=>{if(!b)return"";const u=["B","KB","MB","GB","TB"];let i=0;while(b>=1024&&i<4){b/=1024;i++}return b.toFixed(i>=3?1:0)+" "+u[i]};
const fmtD=t=>new Date(t*1e3).toLocaleDateString(undefined,{weekday:"short",month:"short",day:"numeric"});
const authFail=r=>{if(r.status===401){location.href="login";return true}return false};
const MAIL='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/></svg>';
let D=null,user="",cat="all",hidePending=false;
try{hidePending=localStorage.getItem("rw_hidepending")==="1"}catch(e){}
const canNudge=i=>D.nudge&&D.nudge.enabled&&i.available&&i.can_email&&!(i.requester_watch&&i.requester_watch.finished);
async function nudge(ids,label,btn,kind){
 if(!ids.length)return alert("Nothing to nudge.");
 if(!confirm(kind==="lastcall"?label:`Email ${label}?`))return;
 if(btn){btn.disabled=true;btn.innerHTML=MAIL+"Sending…"}
 try{const r=await fetch("api/nudge",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({ids,kind:kind||"nudge"})});if(authFail(r))return;const j=await r.json();
  if(j.lastcall)D.items.forEach(i=>{if(j.lastcall[i.id]!=null)i.last_call_until=j.lastcall[i.id]});
  if(j.nudges)D.items.forEach(i=>{if(j.nudges[i.id]!=null)i.nudges=j.nudges[i.id];if(ids.includes(i.id)&&kind!=="lastcall")i.nudge_due=false});
  alert(j.ok?"Sent: "+j.sent.map(s=>`${s.name} (${s.count} title${s.count>1?"s":""})`).join(", ")+(j.errors.length?"\nFailed: "+j.errors.join("; "):""):"Failed: "+(j.error||j.errors.join("; ")));
 }catch(e){alert("Failed: "+e)}
 render();
}
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const ago=t=>{if(!t)return"";const s=(Date.now()-new Date(t))/1e3,d=s/86400;return d<1?"today":d<30?Math.floor(d)+"d ago":d<365?Math.floor(d/30)+"mo ago":(d/365).toFixed(1)+"y ago"};
function wtxt(w,tv){return tv?(w.eps_done+" ep"+(w.eps_done==1?"":"s")+(w.eps_started>w.eps_done?" (+"+(w.eps_started-w.eps_done)+" partly)":"")):(w.finished?"✓ "+w.best_pct+"%":w.best_pct+"%")}
function inCat(i,c){
 if(c==="all")return true;
 if(c==="nudge")return i.nudge_due;
 if(c==="requester_not")return i.available&&i.category!=="requester_watched";
 if(c==="nobody")return i.category==="nobody"||i.category==="started";
 if(c==="cleanup")return i.cleanup;
 return i.category===c;
}
function match(i){
 if(user&&i.requester_id!==user)return false;
 if(hidePending&&!i.available&&cat!=="pending")return false;
 if($("type").value&&i.type!==$("type").value)return false;
 const q=$("q").value.trim().toLowerCase();if(q&&!i.title.toLowerCase().includes(q))return false;
 return inCat(i,cat);
}
const hue=s=>{let h=0;for(const c of String(s))h=(h*31+c.charCodeAt(0))%360;return h};
function render(){
 if(!D)return;
 const mine=D.items.filter(i=>!user||i.requester_id===user),av=mine.filter(i=>i.available).length,cnt=c=>mine.filter(i=>inCat(i,c)).length;
 const pc=x=>av?Math.round(x/av*100)+"% of what's ready":"nothing ready yet",nd=D.nudge||{};
 const clb=mine.reduce((t,i)=>t+(i.cleanup?i.size||0:0),0),who=user?(D.users.find(u=>u.id===user)||{}).name:"";
 const S=[["all","Requests",mine.length,av.toLocaleString()+" ready to watch","#818cf8"],
  ["requester_watched","Requester watched",cnt("requester_watched"),pc(cnt("requester_watched")),"#22c55e"],
  ["others_only","Only others watched",cnt("others_only"),pc(cnt("others_only")),"#38bdf8"],
  ["nobody","Nobody watched",cnt("nobody"),pc(cnt("nobody")),"#ef4444"],
  ["nudge","Due for a nudge",cnt("nudge"),!nd.enabled?"email nudges are off":nd.dry_run?"practice mode, nothing sent":"sends at "+nd.hour+":00","#f59e0b"],
  ["cleanup","Cleanup candidates",cnt("cleanup"),D.has_sizes?(fmtB(clb)||"0 B")+" you could free up":"unwatched "+D.cleanup_after_days+"+ days","#f472b6"]];
 $("stats").innerHTML=S.map(([c,k,v,s,col])=>`<div class="stat ${cat===c?"on":""}" data-c="${c}" style="--c:${col}"><div class="k">${k}</div><div class="v">${v.toLocaleString()}</div><div class="s">${esc(s)}</div></div>`).join("");
 $("uh").textContent=user?`showing only ${who} · click the card again to show everyone`:"click a person to see only their requests";
 $("users").innerHTML=D.users.map(u=>{const p=u.available?Math.round(u.watched_self/u.available*100):0,h=hue(u.name);
  return `<div class="u ${user===u.id?"sel":""}" data-id="${esc(u.id)}"><div class="uh"><div class="av" style="background:linear-gradient(135deg,hsl(${h} 70% 58%),hsl(${(h+45)%360} 70% 40%))">${esc(String(u.name||"?")[0].toUpperCase())}</div><div><b>${esc(u.name)}</b><span>watched ${p}% of their requests</span></div></div>
  <div class="r">Requested<i>${u.requested}</i></div><div class="r">Available<i>${u.available}</i></div>
  <div class="r">They watched<i>${u.watched_self}</i></div><div class="r">Anyone watched<i>${u.watched_any}</i></div>
  <div class="r">Nobody watched<i style="color:${u.nobody?"#f87171":"inherit"}">${u.nobody}</i></div>
  ${D.has_sizes?`<div class="r">Unwatched size<i>${fmtB(u.unwatched_bytes)||"0"}</i></div>`:""}
  <div class="bar"><div style="width:${p}%"></div></div>
  ${(()=>{const n=D.items.filter(i=>i.requester_id===u.id&&canNudge(i)).length;return n?`<button class="nb" data-uid="${esc(u.id)}">${MAIL}Nudge all (${n})</button>`:""})()}</div>`}).join("");
 document.querySelectorAll(".u").forEach(e=>e.onclick=()=>{user=user===e.dataset.id?"":e.dataset.id;render()});
 document.querySelectorAll(".u .nb").forEach(b=>b.onclick=ev=>{ev.stopPropagation();const its=D.items.filter(i=>i.requester_id===b.dataset.uid&&canNudge(i));
  nudge(its.map(i=>i.id),`${its[0].requester} about ${its.length} unwatched title${its.length>1?"s":""}`,b)});
 $("filters").innerHTML=Object.entries(CATS).map(([k,v])=>`<button class="chip ${cat===k?"on":""}" data-c="${k}">${v}<i>${cnt(k).toLocaleString()}</i></button>`).join("");
 document.querySelectorAll(".chip,.stat").forEach(e=>e.onclick=()=>{cat=e.dataset.c;render()});
 const items=D.items.filter(match),so=$("sort").value;
 if(so==="ready")items.sort((a,b)=>(b.days_ready??-1)-(a.days_ready??-1));
 else if(so==="size")items.sort((a,b)=>(b.size||0)-(a.size||0));
 if(cat==="cleanup"){const tot=items.reduce((t,i)=>t+(i.size||0),0);
  $("sum").innerHTML=`<div class="sum"><b>${items.length} title${items.length==1?"":"s"}</b> nobody has finished in ${D.cleanup_after_days}+ days${D.has_sizes?` · <b>${fmtB(tot)||"0 B"}</b> you could free up`:" · add Radarr/Sonarr to see sizes"}. Nothing is deleted from here, so remove them in Radarr/Sonarr when you're ready.</div>`}
 else $("sum").innerHTML="";
 $("rc").textContent=`${items.length.toLocaleString()} shown${who?" for "+who:""}`;
 $("list").innerHTML=items.length?items.map(i=>{
  const tv=i.type==="tv",rw=i.requester_watch;let st;
  if(!i.available)st=`<span class="badge dim">⏳ Not available yet</span>`;
  else if(rw&&rw.finished)st=`<span class="badge ok">✓ ${esc(i.requester)} watched it</span>`;
  else if(rw)st=`<span class="badge warn">◐ ${esc(i.requester)} started it</span>`;
  else st=`<span class="badge bad">✗ ${esc(i.requester)} never watched</span>`;
  const others=i.watchers.filter(w=>!w.is_requester);
  if(i.available&&!i.watchers.length)st+=`<span class="badge bad">Nobody watched</span>`;
  if(i.nudges)st+=`<span class="badge dim">${MAIL}nudged ${i.nudges}×</span>`;
  if(i.nudge_due)st+=`<span class="badge warn">${MAIL}nudge due</span>`;
  const lcActive=i.last_call_until&&!(rw&&rw.finished);
  if(lcActive)st+=i.last_call_until*1e3<Date.now()?`<span class="badge bad">⏳ Last call ended ${fmtD(i.last_call_until)} · OK to remove</span>`:`<span class="badge warn">⏳ Last call sent · until ${fmtD(i.last_call_until)}</span>`;
  const ws=i.watchers.map(w=>`<span class="w">${w.is_requester?"★ ":""}${esc(w.name)} · ${wtxt(w,tv)}</span>`).join("");
  const seas=tv&&i.seasons.length?` · S${i.seasons.join(", S")}`:"";
  return `<div class="item"><div class="po">${i.poster?`<img loading="lazy" alt="" src="${esc(i.poster)}">`:`<div class="ph">${esc(String(i.title).split(/\s+/).slice(0,2).map(w=>w[0]||"").join("").toUpperCase())}</div>`}<span class="ty ${tv?"tv":""}">${tv?"SERIES":"MOVIE"}</span></div>
  <div class="body"><div class="t">${esc(i.title)} <small>${esc(i.year)}${seas}</small></div>
  <div class="sub">Requested by <b>${esc(i.requester)}</b>${i.times_requested>1?` (${i.times_requested}×)`:""} · ${ago(i.requested_at)}${i.days_ready!=null?` · ready ${i.days_ready}d`:""}${i.size?` · ${fmtB(i.size)}`:""}</div>
  ${st}<div>${ws||(i.available?'<span class="dim" style="font-size:12px">No plays in Tautulli</span>':"")}</div></div>
  ${(()=>{const n=canNudge(i),l=i.cleanup&&n&&!lcActive;return n||l?`<div class="act">${n?`<button class="nb" data-nid="${i.id}">${MAIL}Nudge ${esc(i.requester)}</button>`:""}${l?`<button class="nb lc" data-lid="${i.id}">⏳ Last call</button>`:""}</div>`:""})()}</div>`}).join("")
  :`<div class="empty">Nothing matches.</div>`;
 document.querySelectorAll("#list .nb[data-nid]").forEach(b=>b.onclick=()=>{const i=D.items.find(x=>x.id==b.dataset.nid);nudge([i.id],`${i.requester} about "${i.title}"`,b)});
 document.querySelectorAll("#list .nb[data-lid]").forEach(b=>b.onclick=()=>{const i=D.items.find(x=>x.id==b.dataset.lid);
  nudge([i.id],`Send ${i.requester} a last-call email for "${i.title}"?\n\nIt says it may be removed after ${fmtD(Date.now()/1e3+D.last_call_days*86400)} unless they watch it. Nothing gets deleted automatically.`,b,"lastcall")});
}
async function load(){
 const r=await fetch("api/data");if(authFail(r))return;const j=await r.json();
 $("err").innerHTML=j.error?`<div class="err">Error: ${esc(j.error)}</div>`:(j.data&&j.data.errors.length?`<div class="err">${j.data.errors.length} warning(s): ${esc(j.data.errors.slice(0,3).join(" | "))}</div>`:"");
 if(j.data){D=j.data;$("lo").style.display=D.login?"":"none";const n=D.nudge,up=new Date(D.generated_at*1e3),P=[];
  P.push(`<span class="pill" title="${esc(up.toLocaleString())}">Updated ${esc(up.toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}))}</span>`);
  if(j.refreshing)P.push(`<span class="pill warn"><span class="dot"></span>Refreshing…</span>`);
  P.push(`<span class="pill">Watched = ${D.watched_percent}%+ played</span>`);
  if(n){$("te").style.display=n.enabled?"":"none";
   P.push(!n.enabled?`<span class="pill">${MAIL}Email nudges off</span>`:n.dry_run?`<span class="pill warn">${MAIL}Nudges in practice mode · nothing is sent</span>`:`<span class="pill ok">${MAIL}Nudges on · sends at ${n.hour}:00</span>`);
   if(n.enabled&&n.due_items)P.push(`<span class="pill">${n.due_items} title${n.due_items==1?"":"s"} due for ${n.due_people} ${n.due_people==1?"person":"people"}</span>`)}
  if(D.missing_titles&&D.missing_titles.length)P.push(`<span class="pill" title="These were removed from TMDB">${D.missing_titles.length} title${D.missing_titles.length==1?"":"s"} Seerr couldn't name</span>`);
  P.push(`<span class="pill" title="RequestWatch version">v${esc(String(D.version||"dev").slice(0,12))}</span>`);
  $("meta").innerHTML=P.join("");render()}
 else $("meta").innerHTML=`<span class="pill">${j.refreshing?"Pulling data from Seerr and Tautulli… (first load can take a minute)":"No data yet."}</span>`;
 if(j.refreshing)setTimeout(load,3000);
}
$("rf").onclick=async()=>{await fetch("api/refresh",{method:"POST"});setTimeout(load,800)};
$("te").onclick=async()=>{const to=prompt("Send a sample nudge email to:");if(!to)return;const r=await fetch("api/test-email",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({to})});const j=await r.json();alert(j.ok?"Sent! Check "+to:"Failed: "+j.error)};
$("hp").checked=hidePending;$("hp").onchange=()=>{hidePending=$("hp").checked;try{localStorage.setItem("rw_hidepending",hidePending?"1":"0")}catch(e){}render()};
$("type").onchange=render;$("sort").onchange=render;
let SET=[],RESET=new Set(),STAB="";
const SDESC={"Watching":"How RequestWatch decides that something was watched.","Email nudges":"Reminder emails for requests that are ready but still unwatched.","Cleanup":"When unwatched titles turn into cleanup candidates. Nothing is ever deleted from here.","Email server":"The mail account that nudge emails are sent from.","Connections":"Where RequestWatch reads requests, watch history and file sizes."};
const cap=s=>String(s).replace(/\b[a-z]/g,c=>c.toUpperCase());
function drawSettings(errs){
 errs=errs||{};const secs=[...new Set(SET.map(f=>f.section))],bad=SET.find(f=>errs[f.key]);
 if(bad)STAB=bad.section;if(!secs.includes(STAB))STAB=secs[0]||"";
 $("stabs").innerHTML=secs.map(s=>`<button class="stab ${s===STAB?"on":""}" data-s="${esc(s)}">${esc(cap(s))}</button>`).join("");
 let html=errs._?`<div class="err" style="margin-top:18px">${esc(errs._)}</div>`:"";
 for(const s of secs){
  html+=`<div class="ssec ${s===STAB?"on":""}" data-s="${esc(s)}"><h3>${esc(cap(s))} Settings</h3><p>${esc(SDESC[s]||"")}</p>`;
  for(const f of SET.filter(x=>x.section===s)){
   const err=errs[f.key]?`<div class="e">${esc(errs[f.key])}</div>`:"";
   const def=f.type!=="secret"&&f.overridden&&!RESET.has(f.key)?`<div class="h">Changed here (container setting: ${esc(f.type==="bool"?(f.default?"on":"off"):(f.default===""?"empty":f.default))})<a data-r="${f.key}">Reset</a></div>`:"";
   const ctl=f.type==="bool"?`<input type="checkbox" id="s_${f.key}" ${f.value?"checked":""}>`
    :f.type==="secret"?`<input type="password" id="s_${f.key}" autocomplete="new-password" placeholder="${f.is_set?"•••••••• saved (leave blank to keep)":"not set"}">`
    :`<input type="${f.type==="int"?"number":"text"}" id="s_${f.key}" value="${esc(f.value)}" ${f.min!=null?`min="${f.min}" max="${f.max}"`:""}>`;
   html+=`<div class="f ${f.type==="bool"?"b":""}"><div class="l"><label for="s_${f.key}">${esc(f.label)}</label>${f.desc?`<small>${esc(f.desc)}</small>`:""}</div><div>${ctl}${def}${err}</div></div>`}
  html+=`</div>`}
 $("sf").innerHTML=html;
 $("stabs").querySelectorAll(".stab").forEach(b=>b.onclick=()=>{STAB=b.dataset.s;document.querySelectorAll("#stabs .stab,#sf .ssec").forEach(e=>e.classList.toggle("on",e.dataset.s===STAB));$("sp").scrollTop=0});
 $("sf").querySelectorAll("a[data-r]").forEach(a=>a.onclick=()=>{const f=SET.find(x=>x.key===a.dataset.r);RESET.add(f.key);f.value=f.default;f.overridden=false;drawSettings()});
}
async function openSettings(){
 $("sp").classList.add("on");document.body.style.overflow="hidden";RESET=new Set();
 const r=await fetch("api/settings");if(authFail(r))return;SET=(await r.json()).settings;drawSettings();
}
function closeSettings(){$("sp").classList.remove("on");document.body.style.overflow=""}
$("st").onclick=openSettings;$("sx").onclick=closeSettings;$("sc").onclick=closeSettings;
$("ss").onclick=async()=>{
 const values={};
 for(const f of SET){const el=$("s_"+f.key);if(!el)continue;
  if(f.type==="bool"){if(el.checked!==!!f.value||RESET.has(f.key))values[f.key]=el.checked}
  else if(f.type==="secret"){if(el.value)values[f.key]=el.value}
  else if(String(el.value)!==String(f.value)||RESET.has(f.key))values[f.key]=el.value}
 $("ss").disabled=true;$("ss").textContent="Saving…";
 try{const r=await fetch("api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({values,reset:[...RESET].filter(k=>!(k in values))})});
  if(authFail(r))return;const j=await r.json();
  if(j.ok){closeSettings();setTimeout(load,800)}else drawSettings(j.errors)}
 finally{$("ss").disabled=false;$("ss").textContent="Save Changes"}
};$("q").oninput=render;load();
</script></body></html>"""


# ---------------------------------------------------------------- login
AUTH_COOKIE = "rw_auth"
AUTH_DAYS = 30
AUTH_SECRET = hashlib.sha256(("requestwatch:" + APP_PASSWORD).encode()).digest()

LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RequestWatch - Log in</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#111827;color:#e6e8ee;font:15px system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
form{background:#1f2937;border:1px solid #374151;border-radius:14px;padding:26px;width:min(320px,88vw)}
h1{font-size:20px;margin:0 0 18px}h1 span{color:#6366f1}input,button{width:100%;box-sizing:border-box;font:inherit;border-radius:9px;padding:10px 12px}
input{background:#111827;border:1px solid #374151;color:#e6e8ee;margin-bottom:12px}button{background:#6366f1;border:0;color:#fff;font-weight:600;cursor:pointer}
p{color:#f85149;font-size:13px;margin:0 0 12px}</style></head><body>
<form method="post" action="login"><h1>Request<span>Watch</span></h1>%ERR%
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
<button>Log in</button></form></body></html>"""


def make_token():
    exp = str(int(time.time()) + AUTH_DAYS * 86400)
    return exp + "." + hmac.new(AUTH_SECRET, exp.encode(), hashlib.sha256).hexdigest()


def token_ok(tok):
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(AUTH_SECRET, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, headers=None):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _authed(self):
        if not APP_PASSWORD:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE and token_ok(v):
                return True
        return False

    def _login_required(self, path):
        if path.startswith("/api/"):
            self._send(401, '{"ok":false,"error":"login required"}', "application/json")
        else:
            self._send(303, "", "text/plain", {"Location": "login"})

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            return self._send(200, "ok", "text/plain")
        if path == "/login":
            if not APP_PASSWORD or self._authed():
                return self._send(303, "", "text/plain", {"Location": "./"})
            return self._send(200, LOGIN_PAGE.replace("%ERR%", ""), "text/html; charset=utf-8")
        if path == "/logout":
            return self._send(303, "", "text/plain", {"Location": "login",
                              "Set-Cookie": f"{AUTH_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
        if not self._authed():
            return self._login_required(path)
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/api/settings":
            self._send(200, json.dumps({"settings": settings_view()}), "application/json")
        elif path == "/api/data":
            with STATE_LOCK:
                payload = json.dumps(STATE)
            self._send(200, payload, "application/json")
        elif path == "/health":
            self._send(200, "ok", "text/plain")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/login":
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            pw = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).get("password", [""])[0]
            if APP_PASSWORD and hmac.compare_digest(pw.encode(), APP_PASSWORD.encode()):
                return self._send(303, "", "text/plain", {"Location": "./", "Set-Cookie":
                                  f"{AUTH_COOKIE}={make_token()}; Path=/; Max-Age={AUTH_DAYS * 86400}; HttpOnly; SameSite=Lax"})
            time.sleep(1.5)  # slow down password guessing
            return self._send(200, LOGIN_PAGE.replace("%ERR%", "<p>Wrong password</p>"), "text/html; charset=utf-8")
        if not self._authed():
            return self._login_required(path)
        if path == "/api/settings":
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)) or b"{}")
                errs = save_settings(body.get("values") or {}, body.get("reset") or [])
                if not errs:
                    REFRESH_EVENT.set()
                return self._send(200, json.dumps({"ok": not errs, "errors": errs, "settings": settings_view()}),
                                  "application/json")
            except Exception as e:
                return self._send(200, json.dumps({"ok": False, "errors": {"_": str(e)}}), "application/json")
        if path == "/api/refresh":
            REFRESH_EVENT.set()
            self._send(202, '{"ok":true}', "application/json")
        elif urllib.parse.urlparse(self.path).path == "/api/nudge":
            if not NUDGE_ENABLED:
                return self._send(403, '{"ok":false,"error":"email nudges are turned off"}', "application/json")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                kind = "lastcall" if body.get("kind") == "lastcall" else "nudge"
                result = manual_nudge(body.get("ids") or [], kind)
                self._send(200, json.dumps(result), "application/json")
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "error": str(e)}), "application/json")
        elif urllib.parse.urlparse(self.path).path == "/api/test-email":
            if not NUDGE_ENABLED:
                return self._send(403, '{"ok":false,"error":"nudges are disabled"}', "application/json")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                to = str(body.get("to", "")).strip()
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
                    raise ValueError("invalid email address")
                with STATE_LOCK:
                    data = STATE["data"] or {"items": []}
                sample = [i for i in data["items"] if i["available"]][:2] or [
                    {"title": "Example Movie", "year": "2024", "type": "movie", "poster": None, "days_ready": 14}]
                sample = [dict(i, days_ready=i.get("days_ready") or 14) for i in sample]
                send_email(to, *nudge_email("Test", sample))
                self._send(200, '{"ok":true}', "application/json")
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "error": str(e)}), "application/json")
        else:
            self._send(404, "not found", "text/plain")

    def log_message(self, *a):
        pass


def main():
    apply_settings(load_settings())
    if not SEERR_API_KEY or not TAUTULLI_API_KEY:
        log.warning("SEERR_API_KEY and/or TAUTULLI_API_KEY not set - data pulls will fail")
    threading.Thread(target=refresher, daemon=True).start()
    log.info("RequestWatch version %s", APP_VERSION)
    log.info("RequestWatch on port %d (Seerr=%s, Tautulli=%s)", PORT, SEERR_URL, TAUTULLI_URL)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
