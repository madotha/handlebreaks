#!/usr/bin/env python3
"""
Handlebreaks web UI
===================

Pages
-----
Files       All scanned videos as a folder tree with codec, resolution, bitrate,
            size and status. Filters by text, codec and status. Files can be
            selected and queued for encoding.
Status      Current encode, queue, latest results, start a scan.
Stats       Distribution of codecs, bitrates, file sizes, resolutions and statuses.

With SCAN_INTERVAL (minutes) set in config.env, the web UI also rescans all shares
automatically once the last scan is that old (see auto_scan_loop).
Settings    The values from config.env, editable in separate sections.

Every page needs a login (auth.py): until an account exists, the web UI only shows the setup
page, unlocked by the setup code printed to the log at startup. The web UI still listens on
127.0.0.1 by default, and docker-compose.yml publishes the port on 127.0.0.1 only.

Start
-----
    python3 webui.py                          # http://127.0.0.1:7979
    python3 webui.py --host 0.0.0.0 --port 7979
Host and port can also be set with WEB_HOST and WEB_PORT.
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import random
import re
import secrets
import sys
import threading
import time
import urllib.parse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from contextlib import closing
from pathlib import Path

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from flask.sessions import SecureCookieSessionInterface
from markupsafe import Markup, escape
from werkzeug.datastructures import MultiDict

import api
import apitokens
import auth
import encoding as enc
import oidc
import funfacts
import plex
import presets
import replacelist

app = Flask(__name__)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  MAX_CONTENT_LENGTH=5 * 1024 * 1024)      # preset uploads


def secret_key():
    """Random key for session cookies, created once per installation."""
    f = enc.DATA_DIR / ".secret_key"
    if not f.exists():
        enc.DATA_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip()


app.secret_key = secret_key()


class SessionInterface(SecureCookieSessionInterface):
    """The session cookie gets the Secure flag whenever the page itself came over HTTPS."""
    def get_cookie_secure(self, app):
        return request.is_secure or super().get_cookie_secure(app)


app.session_interface = SessionInterface()

# ─── Settings ─────────────────────────────────────────────────────────────────

# Notification groups (NOTIFY_EVENTS): value -> label in the settings
EVENT_GROUPS = {
    "encodes": "Encodes finished or failed",
    "runs": "Worker runs finished or interrupted (runs of two or more files)",
    "replaces": "Replaces done or failed, and replaces Plex didn't pick up",
    "scans": "Scans finished or failed (automatic scans only when they find new files)",
    "shares": "Shares or the output folder going offline and coming back",
    "cleanup": "Kept originals deleted automatically",
    "api": "API: tokens about to expire, changes made through the API",
}

# DATE_FORMAT values: the label is the stored value, the strftime pattern renders the server's
# fallback text (static/time.js builds the same order from html[data-date-format])
DATE_FORMATS = {
    "YYYY-MM-DD": "%Y-%m-%d", "DD-MM-YYYY": "%d-%m-%Y", "MM-DD-YYYY": "%m-%d-%Y",
    "DD.MM.YYYY": "%d.%m.%Y", "DD/MM/YYYY": "%d/%m/%Y", "MM/DD/YYYY": "%m/%d/%Y",
}
DEFAULT_DATE_FORMAT = "YYYY-MM-DD"

# Accent colors of the web UI (UI_ACCENT): value -> label; the colors are in static/style.css
# Themes of the web UI (UI_STYLE): value -> label; Modern is static/style.css alone, the others
# add static/theme-<name>.css (light only, own colors instead of the accent)
STYLES = {"modern": "Modern", "retro": "Retro", "millennium": "Millennium"}
ACCENTS = {"amber": "Amber", "blue": "Blue", "teal": "Teal", "violet": "Violet", "pink": "Pink", "graphite": "Graphite"}


def S(key, label, kind, hint="", default=None, **extra):
    """One setting of the Settings pages. kind: text, paths, number, bool, preset, choice
    (extra choices=[(value, label)]), event_groups, secret (never sent to the browser),
    accent or style (the theme picker with previews). default: shown on the form and used when config.env lacks the key (None = no
    default to show). extra: docker=True (only means something in Docker), env=True (an
    environment variable of the same name wins), scope="user" (a personal preference: per
    user once there is a login, for everyone until then), placeholder, modern_only=True (hidden while a
    theme other than Modern is shown), info (the details in the field's ⓘ; hint is one short line under the field, often empty), wiki (page#anchor for "More
    in the wiki")."""
    return {"key": key, "label": label, "kind": kind, "hint": hint, "default": default, "scope": "instance", **extra}


# Settings pages: slug -> (sidebar group, title, [(panel title, [settings])]). The shares
# (library), the Files page filters (pages) and the About page have their own parts in
# settings.html; FILES_DEFAULT_FILTERS and ADDED_FILTERS are in SPECIAL_KEYS.
SETTINGS_PAGES = {
    "library": ("Library", "Shares & scans", [
        ("Scanning", [
            S("SCAN_INTERVAL", "Automatic rescan interval (minutes)", "number", "0 = off.", "0",
              info="Rescans all shares once the last scan is this many minutes old. Only new or changed files are "
                   "read with ffprobe. Runs while the web UI runs (always in Docker).", wiki="Scanning#automatic-rescan"),
            S("FFPROBE_WORKERS", "Parallel ffprobe calls", "number", f"0 = number of CPUs ({os.cpu_count()} here).", "0",
              info="How many files a scan reads at the same time. Lower it if the NAS gets slow during scans.",
              wiki="Scanning#speed-and-resuming"),
        ]),
    ]),
    "encoding": ("Encoding", "Encoding", [
        ("Default preset", [
            S("DEFAULT_PRESET", "Default preset", "preset", "For every share without its own preset.",
              info="A preset chosen when queueing wins over the share's preset, and that one over this default.",
              wiki="Presets"),
        ]),
        ("Output", [
            S("ENCODED_DIR", "Output folder", "paths", "Finished encodes wait here for your review.",
              info="Kept originals go to its .replaced folder."),
        ]),
        ("Worker", [
            S("WORKER_ENABLED", "Encode inside the Docker container", "bool", "", "1", docker=True, env=True,
              info="Turn it off when the Mac encodes natively (launchd and encode.sh) and the container only runs "
                   "the web UI and scans.", wiki="Setup-C-Docker-and-Native-Encoding"),
        ]),
    ]),
    "replace": ("Review & replace", "Replace", [
        ("File names", [
            S("RENAME_CODEC_TAGS", "Codec tags in file names", "text", "codec=tag pairs, e.g. hevc=x265 av1=AV1.", "",
              placeholder="hevc=x265 av1=AV1 vvc=VVC h264=x264",
              info="Replace… suggests the original name with its codec tag (h264, x264, H.264, AVC, XviD …) replaced "
                   "by the encode's codec. Empty = hevc=x265 av1=AV1 vvc=VVC h264=x264.",
              wiki="Replacing-Originals"),
            S("RENAME_GROUP", "Your release group", "text", "Optional. Empty = keep the original group.", "",
              info="Replaces the release group after the codec tag. With “donm”, “…h264-NTB.mkv” becomes "
                   "“…x265-donm.mkv”."),
            S("RENAME_QUALITY", "Add the quality after the release group", "bool", "E.g. x265-donm.rf20 or x265-donm.avg2000.", "1",
              info="Taken from the preset the file was encoded with: rf<RF value> for constant quality, "
                   "avg<kbit/s> for an average bitrate."),
        ]),
        ("Language tag", [
            S("RENAME_LANGUAGES", "Set the language tag from the audio tracks", "bool",
              "Off: the original name's language words are kept.", "0",
              info="Replace… then reads the encode's audio tracks and puts the matching tag into the suggested "
                   "name, in place of language words like german, dl, subbed or geresp. Commentary and audio "
                   "description tracks don't count. If no audio track has a language, the name stays as it is. "
                   "Only the part after the episode number or year and before the codec tag is changed.",
              wiki="Replacing-Originals#language-tag"),
            S("RENAME_LANG_MAIN", "Main language", "text", "Language code, e.g. ger, eng or fre.", "ger",
              info="The ISO 639-2 code as video files tag it. ger and deu both mean German."),
            S("RENAME_LANG_MULTI", "Tag for the main language plus others", "text", "", "german.dl",
              info="Used when an audio track is in the main language and at least one in another language."),
            S("RENAME_LANG_ONLY", "Tag for the main language only", "text", "", "german"),
            S("RENAME_LANG_OTHER", "Without audio in the main language", "choice", "", "none",
              choices=[("none", "No language tag"), ("original", "Language of the first audio track, e.g. norwegian")],
              info="Sonarr and Radarr read a name without a language tag as the series' or movie's original "
                   "language."),
            S("RENAME_LANG_SUBS", "Added when only the subtitles are in the main language", "text",
              "Optional, e.g. subbed. Empty = nothing.", "",
              info="Subtitles never make a file count as the main language. Careful: Sonarr and Radarr read "
                   "“german.subbed” as German."),
            S("RENAME_LANG_TOKENS", "Language words to replace", "text", "Empty = the built-in list.", "",
              placeholder="german dl dubbed subbed multi …",
              info="Words of the original name, separated by spaces, that are removed before the tag is put in. "
                   "The built-in list covers common language words of release names: german, ger, deu, dl, ml, "
                   "multi, dubbed, subbed, engsub, geresp, english, french, spanish, japanese and more."),
        ]),
        ("Originals", [
            S("KEEP_ORIGINALS", "Keep originals when replacing", "bool",
              "The default of “Keep the original” in the Replace dialogs.", "1",
              info="On: the original goes to the .replaced folder in the output folder. Off: it's deleted right "
                   "after the move. Each replace can still change it.", wiki="Replacing-Originals"),
            S("KEEP_ORIGINALS_DAYS", "Delete kept originals after (days)", "number", "0 = never.", "0",
              info="Kept originals (Status → Kept originals) are deleted permanently once they were kept that long. "
                   "Checked hourly while the web UI runs. Originals whose replacement is missing are never deleted."),
        ]),
    ]),
    "plex": ("Integrations", "Plex", [
        ("Connection", [
            S("PLEX_URL", "Plex server URL", "text", "E.g. http://127.0.0.1:32400. Empty = off.", "",
              info="After Replace…, Plex scans the file's folder (once for all replaces in it) and analyzes files "
                   "replaced under the same name; the web UI then checks that Plex lists the new file. Several "
                   "addresses separated by spaces are tried in order.", wiki="Replacing-Originals#plex"),
            S("PLEX_TOKEN", "Plex token", "secret", "Stored in config.env and never shown again.",
              info="Your X-Plex-Token. It's only sent to the server it was entered for: when the URL points to a "
                   "new server, enter it again.", wiki="Replacing-Originals#plex"),
            S("PLEX_PATH_MAP", "Path mapping to Plex", "text", "Only if Plex sees the library under other paths.", "",
              info="Worker path=Plex path, several separated by ;. E.g. with Plex on the NAS: "
                   "/Users/me/nfs/PlexMedia=/volume1/PlexMedia. Empty = the same paths."),
        ]),
    ]),
    "obsidian": ("Integrations", "Obsidian", [
        ("Notes", [
            S("NOTE_DIR", "Notes folder", "paths", "Empty = no notes.",
              info="Where “Encoding To-Do.md” and “Encoding Status.md” are written, e.g. a folder in your vault."),
            S("STATUS_NOTE_ENABLED", "Update the status note every minute while encoding", "bool", "", "0"),
        ]),
    ]),
    "appearance": ("Interface", "Appearance", [
        ("Theme", [
            S("UI_STYLE", "Theme", "style", "", "modern", choices=list(STYLES.items()), scope="user",
              info="Retro is inspired by Windows ME, Millennium by Windows XP. Both are light only and use "
                   "their own colors, so Mode and Accent color apply to Modern only. “Use in this browser only” "
                   "keeps a theme for one browser, e.g. Modern on the phone and Retro on the desktop."),
            S("UI_THEME", "Mode", "choice", "", "auto",
              choices=[("auto", "Follow the system"), ("light", "Light"), ("dark", "Dark")], scope="user",
              modern_only=True, info="The theme button (in the sidebar, on phones below the list of settings) changes it for one browser only."),
            S("UI_ACCENT", "Accent color", "accent", "", "amber", choices=list(ACCENTS.items()), scope="user",
              modern_only=True, info="The color of buttons, links and selections. Status and codec colors stay the same."),
        ]),
        ("Text and layout", [
            S("UI_TEXT_SIZE", "Text size", "choice", "", "normal",
              choices=[("small", "Small"), ("normal", "Normal"), ("large", "Large")], scope="user",
              info="Scales text, buttons and tables together."),
            S("UI_DENSITY", "Density", "choice", "", "comfortable",
              choices=[("comfortable", "Comfortable"), ("compact", "Compact")], scope="user",
              info="Compact fits more rows of the Files and Status lists on the screen. Phones keep their larger rows."),
            S("DATE_FORMAT", "Date format", "choice", "", DEFAULT_DATE_FORMAT,
              choices=[(f, f) for f in DATE_FORMATS], scope="user",
              info="How dates are shown everywhere in the web UI, always followed by the time (24 h)."),
        ]),
        ("Accessibility", [
            S("UI_CONTRAST", "Contrast", "choice", "", "normal",
              choices=[("normal", "Normal"), ("more", "More contrast")], scope="user",
              info="More contrast makes secondary text and borders darker (lighter in dark mode)."),
            S("UI_MOTION", "Animations", "choice", "", "system",
              choices=[("system", "Follow the system"), ("reduce", "Reduced")], scope="user",
              info="Reduced turns off sliding bars, popups and spinners."),
        ]),
    ]),
    "notifications": ("Interface", "Notifications", [
        ("Popups", [
            S("NOTIFY_SECONDS", "Hide notifications after (seconds)", "number", "0 = keep them until closed.", "8",
              scope="user", info="Notifications pop up in a corner of every open page of the web UI. Hovering one "
                                 "keeps it open.", wiki="Web-UI#notifications"),
            S("NOTIFY_ERRORS_STAY", "Keep errors until closed", "bool", "", "1", scope="user",
              info="Failed encodes, replaces and scans stay until you close them, whatever the time above."),
        ]),
        ("Events", [
            S("NOTIFY_EVENTS", "Notify about", "event_groups", "", " ".join(EVENT_GROUPS), scope="user",
              info="Your own actions (queueing, removing, deleting) aren't notified: the page confirms them right away.",
              wiki="Web-UI#notifications"),
        ]),
    ]),
    "pages": ("Interface", "Pages", [
        ("Status page", [
            S("HISTORY_KEEP_DAYS", "Keep history entries visible (days)", "number", "0 = always show.", "30",
              scope="user", info="The Status page's History hides results and replaces older than this. "
                                 "Nothing is deleted."),
        ]),
    ]),
    "security": ("System", "Login & security", [
        ("Password", [
            S("AUTH_PASSWORD_LOGIN", "Sign in with user name and password", "bool",
              "Can only be turned off once single sign-on has worked.", "1", env=True,
              info="So you can't lock yourself out: if single sign-on stops being set up, the password login comes "
                   "back by itself. Turning it off signs out every device signed in with the password, this one "
                   "too if it was. The environment variable AUTH_PASSWORD_LOGIN (1 = on, 0 = off) wins over this.",
              wiki="Web-UI#signing-in"),
        ]),
        ("Single sign-on (OIDC)", [
            S("AUTH_OIDC_ENABLED", "Sign in with an OpenID Connect provider", "bool",
              "E.g. Pocket ID, Authelia, Authentik or Keycloak.", "0", env=True,
              info="Register Handlebreaks there as a client, with the redirect URL shown below.",
              wiki="Web-UI#single-sign-on-oidc"),
            S("AUTH_OIDC_NAME", "Provider name", "text", "On the sign-in button: “Sign in with …”.", "", env=True,
              placeholder="Pocket ID"),
            S("AUTH_OIDC_ISSUER", "Issuer URL", "text", "Must use https.", "", env=True,
              placeholder="https://id.example.com",
              info="The provider's address, as its /.well-known/openid-configuration names it, e.g. https://id.example.com."),
            S("AUTH_OIDC_CLIENT_ID", "Client ID", "text", "", "", env=True),
            S("AUTH_OIDC_CLIENT_SECRET", "Client secret", "secret", "Empty for a public client (PKCE only).", env=True,
              info="Never shown again or sent to the browser, only to the provider. A changed issuer or client ID "
                   "needs it again."),
            S("AUTH_OIDC_SCOPES", "Scopes", "text", "Add groups to allow groups below.", "openid profile email", env=True,
              info="Pocket ID and Authelia send the groups claim only with the groups scope."),
            S("AUTH_OIDC_ALLOWED_USERS", "Allowed users", "text", "Separated by spaces; * = everyone.", "", env=True,
              info="User names, e-mail addresses or subject IDs. * lets in everyone the provider lets sign in to this "
                   "client. Either this or the allowed groups must be set."),
            S("AUTH_OIDC_ALLOWED_GROUPS", "Allowed groups", "text", "Separated by spaces.", "", env=True,
              info="Members of these groups (the groups claim) may sign in."),
            S("AUTH_OIDC_REDIRECT_URL", "Redirect URL", "text", "Only behind a reverse proxy that changes the address.",
              "", env=True, placeholder="https://handlebreaks.example.com/login/oidc/callback",
              info="The full address of /login/oidc/callback as the browser sees it. Empty = taken from the page's address."),
        ]),
        ("Sessions", [
            S("AUTH_SESSION_DAYS", "Stay signed in for (days)", "number", "0 = until the browser closes.", "30",
              info="How long “Keep me signed in” lasts on a device without signing in again. Without it, the browser "
                   "forgets the login when it closes."),
        ]),
    ]),
    "api": ("System", "API", [
        ("API", [
            S("API_ENABLED", "Answer API requests", "bool", "", "1", env=True,
              info="Off: every /api/ address answers 404, and tokens are kept. On: only requests with a valid token "
                   "get anything.", wiki="API"),
            S("API_TRUSTED_PROXIES", "Trusted reverse proxies", "text", "Empty = the connecting address counts.", "",
              env=True, placeholder="172.18.0.0/16",
              info="Addresses or networks of reverse proxies whose X-Forwarded-For header names the real client. "
                   "Used for the allowed addresses of a token."),
        ]),
    ]),
    "about": ("System", "About", []),
}
# Former section slugs (bookmarks, older links) -> page
OLD_SECTIONS = {"notes": "obsidian", "display": "appearance", "files": "pages", "status": "pages",
                "scans": "library", "worker": "encoding"}
SETTINGS = {s["key"]: s for _, _, panels in SETTINGS_PAGES.values() for _, fields in panels for s in fields}
# Settings with their own form parts (Settings -> Pages, Settings -> Library)
SPECIAL_KEYS = {"FILES_DEFAULT_FILTERS", "ADDED_FILTERS"}
SHARE_KEY_RE = re.compile(r"SHARE_\d+(_NAME|_PRESET)?")

# Defaults the code uses when a key is missing from an older config.env: shown on the form, so
# saving a page doesn't turn them into 0 / off
SETTING_DEFAULTS = {k: s["default"] for k, s in SETTINGS.items() if s["default"] is not None}

# Settings overridden by an environment variable of the same name (docker-entrypoint.sh)
ENV_OVERRIDES = {k for k, s in SETTINGS.items() if s.get("env")}


def date_format():
    """The configured DATE_FORMAT, or the default if it's missing or unknown."""
    value = (enc.CONFIG.get("DATE_FORMAT") or "").strip().upper()   # loaded for each request
    return value if value in DATE_FORMATS else DEFAULT_DATE_FORMAT


def appearance():
    """The Appearance settings for <html> (data-* attributes, read by static/style.css):
    each value checked against its choices, default if unknown."""
    out = {}
    for key in ("UI_STYLE", "UI_THEME", "UI_ACCENT", "UI_TEXT_SIZE", "UI_DENSITY", "UI_CONTRAST", "UI_MOTION"):
        s = SETTINGS[key]
        value = (enc.CONFIG.get(key) or "").strip().lower()
        out[key[3:].lower()] = value if value in dict(s["choices"]) else s["default"]
    return out

# Allowed: everything except characters that could run code in config.env (read by zsh)
# or end the quotes. $ only as $HOME or ${HOME}.
FORBIDDEN_RE = re.compile(r'["`\\\n\r]|\$(?!HOME\b|\{HOME\})')


def raw_config():
    """Values as written in config.env ($HOME not expanded), otherwise from the template."""
    src = enc.CONFIG_FILE if enc.CONFIG_FILE.exists() else enc.EXAMPLE_CONFIG
    return enc.parse_config(src, expand=False)


def share_list(cfg):
    """The shares for the Library settings: config values as written, path checks, preset
    name, number of files and last scan."""
    info = share_info()
    names = dict(preset_choices())
    out = []
    for sh in enc.shares(cfg):
        n = sh["n"]
        preset = cfg.get(f"SHARE_{n}_PRESET", "")
        out.append(dict(sh, folder=cfg.get(f"SHARE_{n}", ""), raw_name=cfg.get(f"SHARE_{n}_NAME", ""),
                        checks=path_checks(cfg.get(f"SHARE_{n}", "")), preset_id=preset,
                        preset_name=names.get(preset, preset) if preset else None,
                        **info.get(sh["prefix"], {"files": 0, "scanned": None})))
    return out


@app.route("/settings/shares/<n>", methods=["POST"])
def share_save(n):
    """Add a share (n = "new", gets the next free number) or change one."""
    cfg = raw_config()
    if n != "new" and (not n.isdigit() or not cfg.get(f"SHARE_{n}")):
        abort(404)
    folder, name, preset = (request.form.get(k, "").strip() for k in ("folder", "name", "preset"))
    problem = ("Enter the share's folder. To remove a share, use its delete button." if not folder else
               'Not allowed: " ` \\ line breaks and $ (except $HOME).' if any(FORBIDDEN_RE.search(v) for v in (folder, name)) else
               "Unknown preset." if preset and preset not in dict(preset_choices()) else None)
    if problem:
        flash(problem, "error")
        return redirect(url_for("settings", section="library", open=f"share{n}" if n != "new" else "new"))
    num = enc.next_share_number() if n == "new" else int(n)
    name = name or Path(enc.path_list(os.path.expandvars(folder))[0]).name or f"Share {num}"
    enc.write_config({f"SHARE_{num}": folder, f"SHARE_{num}_NAME": name, f"SHARE_{num}_PRESET": preset})
    flash(f"Share \"{name}\" {'added' if n == 'new' else 'saved'}."
          + (" Start its initial scan with the scan button." if n == "new" else ""), "ok")
    return redirect(url_for("settings", section="library"))


@app.route("/settings/shares/<int:n>/delete", methods=["POST"])
def share_delete(n):
    """Remove a share: its settings are commented out, so its number stays reserved."""
    cfg = raw_config()
    current = enc.shares(cfg)
    share = next((s for s in current if s["n"] == n), None)
    if not share:
        abort(404)
    if len(current) == 1:
        flash("At least one share is needed. Add another one before removing this one.", "error")
    else:
        enc.write_config({f"SHARE_{n}": None, f"SHARE_{n}_NAME": None, f"SHARE_{n}_PRESET": None})
        flash(f"Removed {share['name']}. Its files disappear from the list with the next scan.", "ok")
    return redirect(url_for("settings", section="library"))


def path_checks(value):
    """For each path of a ":" list: (path, exists)."""
    return [(p, os.path.exists(p)) for p in enc.path_list(os.path.expandvars(value))]


def share_info():
    """Key prefix -> {"files": number of files in the inventory, "scanned": last scan time}."""
    with closing(db()) as con:
        counts = dict(con.execute("SELECT substr(key, 1, instr(key, '/') - 1), COUNT(*) FROM files GROUP BY 1"))
    scans = enc.share_scans()
    return {p: {"files": counts.get(p, 0), "scanned": scans.get(p)} for p in enc.ROOT_CANDIDATES}


def url_hosts(value):
    """{(host, port)} of the addresses in a PLEX_URL value (several separated by spaces)."""
    out = set()
    for u in value.split():
        p = urllib.parse.urlsplit(u if "://" in u else "http://" + u)
        try:
            out.add(((p.hostname or "").lower(), p.port))
        except ValueError:                      # a port that isn't a number
            out.add(((p.hostname or "").lower(), None))
    return out


def stored_plex():
    """PLEX_URL and PLEX_TOKEN as stored in config.env, $HOME expanded."""
    full = enc.parse_config(enc.CONFIG_FILE) if enc.CONFIG_FILE.exists() else {}
    return full.get("PLEX_URL", ""), full.get("PLEX_TOKEN", "")


def token_for(url, token=""):
    """The token to use with url: the one entered, else the stored one, but only if url
    names no server it wasn't entered for (so a changed URL never receives it)."""
    if token:
        return token
    old_url, old_token = stored_plex()
    return old_token if old_token and url_hosts(url) <= url_hosts(old_url) else ""


def plex_status(url, token, mapping):
    """(ok, message) of a connection test (the token is never shown)."""
    if not url:
        return False, "Enter the Plex server URL."
    if not token:
        return False, "Enter the Plex token."
    try:
        sections = plex.Plex(url, token, timeout=5).sections()
    except plex.PlexError as e:
        return False, str(e)
    mapping = plex.path_map({"PLEX_PATH_MAP": mapping})
    shared = [t for _, t, locs in sections if any(any(plex.to_plex(p, mapping).startswith(l + "/") or plex.to_plex(p, mapping) == l
              for p in paths for l in locs) for paths in enc.ROOT_CANDIDATES.values())]
    return True, (f"Connected; token accepted. {len(sections)} libraries"
                  + (f", matching your shares: {', '.join(shared)}." if shared else "; none matches a share path."))


def share_presets():
    """Key prefix -> {"id", "name", "source", "share"}: the preset a share's files get when no
    preset is chosen ("Share's preset"): the share's own (source "share") or DEFAULT_PRESET
    ("default"). Read once per request."""
    if "share_presets" in g:
        return g.share_presets
    cfg = enc.parse_config(enc.CONFIG_FILE) if enc.CONFIG_FILE.exists() else {}
    default = cfg.get("DEFAULT_PRESET", "")
    out = {}
    for sh in enc.shares(cfg):
        pid = sh["preset"] or default
        out[sh["prefix"]] = {"id": pid, "name": presets.name_of(pid) if pid else "no preset",
                             "source": "share" if sh["preset"] else "default", "share": sh["name"]}
    g.share_presets = out
    return out


@app.template_global()
def share_preset(key):
    """The preset "Share's preset" means for this file (see share_presets())."""
    return share_presets().get(key.split("/", 1)[0], {"id": "", "name": "?", "source": "default", "share": ""})


@app.template_global()
def share_presets_json():
    """For static/sharepreset.js: prefix -> [share name, preset name, source]."""
    return json.dumps({p: [v["share"], v["name"], v["source"]] for p, v in share_presets().items()})


def preset_phrase(keys, preset=None):
    """'with preset "X"' for messages; without a chosen preset the share's (or default) preset by name."""
    if preset:
        return f'with preset "{presets.name_of(preset)}"'
    used = {}
    for k in keys:
        sp = share_preset(k)
        used.setdefault(sp["name"], sp["source"])
    if len(used) == 1:
        name, source = next(iter(used.items()))
        return f'with "{name}" (the ' + ("share's" if source == "share" else "default") + ' preset)'
    return "with each share's preset (" + ", ".join(f'"{n}"' for n in used) + ")"


def preset_choices():
    """[(id, name)] of all presets, for dropdowns."""
    return [(pid, p.get("PresetName", pid)) for pid, p in presets.all_presets()]


# ─── Background scan ──────────────────────────────────────────────────────────

SCAN = {"running": False, "started": None, "finished": None, "error": None, "summary": None, "label": None}
SCAN_GUARD = threading.Lock()


def start_background_scan(label, only=None, force=False, path=None, auto=False):
    """Start a scan in a background thread. Returns the thread, or None if a scan is
    already running. auto: started by auto_scan_loop (notifies only about new files)."""
    with SCAN_GUARD:
        if SCAN["running"]:
            return None
        SCAN.update(running=True, started=enc.now_str(), finished=None, error=None, summary=None, label=label,
                    auto=auto)
        thread = threading.Thread(target=run_scan, args=(only, force, path), daemon=True)
        thread.start()
        return thread


def about_minutes(seconds):
    """'about 5 min' / 'about 1 h 20 min' / 'less than a minute'."""
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute"
    return f"about {minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"about {minutes} min"


def scan_view():
    """The running scan for the pages (web UI or command line): label, phase, percentage of the
    phase (None = unknown), details, time left and own (started by this web UI, so SCAN will hold
    its result); None when no scan runs."""
    p = enc.scan_progress()
    if not p:
        if not SCAN["running"]:
            return None
        started = to_datetime(SCAN["started"])
        return {"label": SCAN["label"], "phase": "Checking files", "pct": None, "detail": "", "eta": "", "own": True,
                "started": started.isoformat(timespec="minutes") if started else ""}
    shares = p.get("shares") or []
    if SCAN["running"] and SCAN["label"]:
        label = SCAN["label"]
    elif set(shares) >= set(enc.ROOT_CANDIDATES):
        label = "Scan of all shares"
    else:
        label = "Scan of " + ", ".join(enc.SHARE_NAMES.get(x, x) for x in shares)
    now = time.time()
    view = {"label": label, "phase": "", "pct": None, "detail": "", "eta": "", "own": SCAN["running"],
            "started": datetime.fromtimestamp(p["started"]).astimezone().isoformat(timespec="minutes")}
    if p["phase"] == "listing":
        expected, found, checked = p.get("expected") or 0, p.get("found") or 0, p.get("checked") or 0
        view["phase"] = "Listing files"
        if checked:
            view["detail"] = f"{checked:,} of {found:,} files checked"
        else:
            view["detail"] = f"{found:,} of about {expected:,} files found" if expected else f"{found:,} files found"
        if expected:
            view["pct"] = min(int((found + checked) * 50 / max(expected, found)), 99)
    elif p["phase"] == "probing":
        done, total = p.get("probed") or 0, p.get("to_probe") or 0
        view["phase"] = "Reading files with ffprobe"
        view["detail"] = f"{done:,} of {total:,} file{'s' if total != 1 else ''} read"
        view["pct"] = min(int(done * 100 / total), 99) if total else 0
        took = now - (p.get("probe_started") or now)
        if done and took > 10:
            view["eta"] = about_minutes((total - done) * took / done) + " left"
    else:
        view["phase"] = "Saving the results"
        view["pct"] = 99
    return view


def scan_interval(cfg):
    """SCAN_INTERVAL in minutes; 0 (off) if missing or invalid."""
    try:
        return max(int(cfg.get("SCAN_INTERVAL") or 0), 0)
    except ValueError:
        return 0


def next_auto_scan(cfg):
    """When the next automatic scan is due (datetime), or None if it's off."""
    minutes = scan_interval(cfg)
    if not minutes:
        return None
    last = enc.last_scan()
    try:
        return datetime.strptime(last, "%Y-%m-%d %H:%M") + timedelta(minutes=minutes)
    except (TypeError, ValueError):             # never scanned: due now
        return datetime.now()


def auto_scan_tick():
    """One check of the automatic rescan: start a scan of all shares if one is due."""
    cfg = enc.load_config()
    enc.apply_config(cfg)
    due = next_auto_scan(cfg)
    if due and datetime.now() >= due and not offline_now():   # waits until every share is back
        start_background_scan(f"Automatic scan of all shares (every {scan_interval(cfg)} min)", auto=True)


def auto_scan_loop():
    """Checks once a minute whether an automatic scan is due (SCAN_INTERVAL)."""
    while True:
        time.sleep(60)
        try:
            auto_scan_tick()
        except SystemExit as e:                 # e.g. config.env incomplete: try again later
            print(f"Automatic scan skipped: {e}", file=sys.stderr)
        except Exception as e:                  # keep the loop alive
            print(f"Automatic scan failed: {type(e).__name__}: {e}", file=sys.stderr)


def originals_purge_loop():
    """Deletes kept originals older than KEEP_ORIGINALS_DAYS: two minutes after the start, then hourly."""
    time.sleep(120)
    while True:
        try:
            enc.apply_config(enc.load_config())
            count, freed, held = enc.purge_kept()    # held back ones show their warning on the Status page
            if count:
                _KEPT_GEN[0] += 1
                notify("purge", None, f"{count:,} kept original{'s' if count != 1 else ''} older than "
                                      f"{enc.keep_originals_days()} days, {fmt_size(freed)} freed."
                                      + (f" {held:,} kept: the file that replaced {'it' if held == 1 else 'them'} is missing "
                                         "or can't be checked." if held else ""))
                print(f"{enc.now_str()} {count} kept original(s) older than {enc.keep_originals_days()} days "
                      f"deleted, {fmt_size(freed)} freed.", file=sys.stderr)
        except SystemExit as e:                 # e.g. config.env incomplete: try again later
            print(f"Deleting old originals skipped: {e}", file=sys.stderr)
        except Exception as e:                  # keep the loop alive
            print(f"Deleting old originals failed: {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(3600)


REPLACE_SYNC = threading.Lock()


def sync_replaces():
    """Bring finished replace jobs into the database: rescan the folder of each (new or
    changed files only), then mark the job as synced. Runs in the background and when a
    page asks for a job's result, so it happens even if nobody waits on the page.
    Returns False if a scan was running and blocked it (tried again later)."""
    with REPLACE_SYNC:
        jobs = enc.unsynced_replaces()
        if not jobs:
            return True
        enc.apply_config(enc.load_config())
        folders = {}
        for f, job in jobs:
            folders.setdefault(job["key"].rsplit("/", 1)[0], []).append((f, job))
        for folder, items in folders.items():
            done = [j for _, j in items if j.get("state") == "done"]
            if done:
                with closing(db()) as con:      # the new file keeps the original's "date added"
                    added = {j["key"]: con.execute("SELECT added FROM files WHERE key = ?", (j["key"],)).fetchone()
                             for j in done}
                try:
                    enc.scan(enc.load_state(), path=folder)
                except SystemExit as e:
                    if "already running" in str(e):
                        return False
                    print(f"Replace sync of {folder}: {e}", file=sys.stderr)   # e.g. share offline
                with closing(db()) as con, con:
                    enc.touch_files(con)
                    con.executemany("UPDATE files SET added = ? WHERE key = ?",
                                    [(added[j["key"]][0], j["new_key"]) for j in done
                                     if added.get(j["key"]) and added[j["key"]][0] and j.get("new_key")])
            for f, job in items:
                enc.mark_replace_synced(f, job)
            kind = lambda job: "rename" if job.get("rename") else "replace"
            enc.add_events([(kind(job) + "_done", job.get("new_key") or job["key"], None, None)
                            if job.get("state") == "done" else
                            (kind(job) + "_failed", job["key"], job.get("message"), None) for _, job in items])
        return True


# ─── Replace progress (the bar at the top of the Status and Files pages) ─────────
# The bar covers a "wave": the replaces still ongoing plus the finished ones that settled
# after the oldest of the wave was requested (job ids start with the request time, a result's
# last change is when it settled), so it needs no memory and survives reloads and restarts;
# new ones join it. Once all have settled, the bar shows a summary for RP_SUMMARY seconds.

RP_SUMMARY = 12
_RP = {"ids": set(), "ended": None, "stamp": None, "last": None}
_RP_LOCK = threading.Lock()
_RP_JOBS = {}           # file -> (mtime_ns, job): job files are only read again when they change


def _rp_requested(job_id):
    """Epoch of the request, from the job id (YYYYmmdd-HHMMSS-ffffff[-n])."""
    try:
        return datetime.strptime(job_id[:22], "%Y%m%d-%H%M%S-%f").timestamp()
    except ValueError:
        return 0.0


def _rp_job(f):
    """(job, time of the file's last change) of a job file, None if it isn't there."""
    try:
        mtime = f.stat().st_mtime_ns
        cached = _RP_JOBS.get(f)
        if not cached or cached[0] != mtime:
            cached = _RP_JOBS[f] = (mtime, json.loads(f.read_text(encoding="utf-8")))
    except (ValueError, OSError):
        return None
    return cached[1], mtime / 1e9


def _rp_jobs(folder):
    """{job id: _rp_job()} of a folder"""
    jobs = {f.stem: _rp_job(f) for f in folder.glob("*.json")} if folder.exists() else {}
    return {i: job for i, job in jobs.items() if job}


def _rp_stage(job, where):
    """waiting (worker hasn't taken it: can be cancelled), moving (the worker moves the files),
    checking (moved; list or Plex not updated yet), done, failed, cancelled. where: the folder
    the job is in ("waiting", "moving" or "" for finished)."""
    if where:
        return where
    if job.get("state") in ("failed", "cancelled"):
        return job["state"]
    if not job.get("synced") or (job.get("plex") or {}).get("state") in ("pending", "scanning"):
        return "checking"
    return "done"


def _rp_label(job, stage):
    plex_state = (job.get("plex") or {}).get("state")
    if stage == "waiting":
        return "waiting for the worker"
    if stage == "moving":
        return "moving the files"
    if stage == "cancelled":
        return "cancelled"
    if stage == "failed":
        return job.get("message", "failed").removeprefix("Not replaced: ")
    if not job.get("synced"):
        return "moved, updating the list"
    return {"pending": "Plex: scan in a moment", "scanning": "Plex: checking", "ok": "Plex ✓",
            "failed": "Plex ✗ " + ((job.get("plex") or {}).get("reason") or ""), "skipped": "Plex ✗ not in a library"}.get(plex_state, "done")


def replace_progress():
    """All replaces of the current session for the progress bar: counts per stage, Plex
    counts and one line per file. Cheap while nothing happens: the answer is reused as long
    as replace/ and replace-done/ are unchanged and nothing is ongoing."""
    now = time.time()
    with _RP_LOCK:
        stamp = tuple(d.stat().st_mtime_ns if d.exists() else 0
                      for d in (enc.REPLACE_DIR, enc.REPLACE_RUNNING, enc.REPLACE_DONE))
        if _RP["ended"] and now - _RP["ended"] > RP_SUMMARY:
            _RP.update(ids=set(), ended=None, last=None)   # the summary was shown long enough
        if not _RP["ids"] and _RP["stamp"] == stamp and _RP["last"] is not None:
            return _RP["last"]
        waiting = _rp_jobs(enc.REPLACE_DIR)
        moving = _rp_jobs(enc.REPLACE_RUNNING)
        finished = _rp_jobs(enc.REPLACE_DONE)
        changed = {i: t for i, (_, t) in finished.items()}
        jobs = {i: j for i, (j, _) in {**finished, **moving, **waiting}.items()}
        where = {**{i: "moving" for i in moving}, **{i: "waiting" for i in waiting}}
        open_ids = {i for i, j in jobs.items() if _rp_stage(j, where.get(i)) in ("waiting", "moving", "checking")}
        if open_ids:
            wave = set(open_ids)
            while True:                         # add what settled after the wave's first request
                start = min(_rp_requested(i) for i in wave)
                more = {i for i, t in changed.items() if i not in wave and t >= start}
                if not more:
                    break
                wave |= more
            _RP.update(ids=wave, ended=None)
        elif _RP["ids"] and not _RP["ended"]:
            _RP["ended"] = now                  # all settled: summary of the same ids
        counts = {"waiting": 0, "moving": 0, "checking": 0, "done": 0, "failed": 0, "cancelled": 0}
        plex_counts = {"ok": 0, "open": 0, "failed": 0}
        has_plex = False
        items = []
        for i in sorted(_RP["ids"]):
            job = jobs.get(i)
            if job is None:                     # result deleted ("Delete history data…")
                continue
            stage = _rp_stage(job, where.get(i))
            counts[stage] += 1
            plex_state = (job.get("plex") or {}).get("state")
            if plex_state:
                has_plex = True
                plex_counts["ok" if plex_state == "ok" else "open" if plex_state in ("pending", "scanning") else "failed"] += 1
            items.append({"id": i, "name": job.get("new_name") or job["key"].rsplit("/", 1)[-1], "stage": stage,
                          "label": _rp_label(job, stage)})
        result = {"active": bool(open_ids), "finished": bool(items) and not open_ids,
                  "total": len(items), **counts, "plex": plex_counts if has_plex else None, "items": items}
        _RP.update(stamp=stamp, last=result)
        return result


def list_progress(jobs):
    """How the replaces started from the Replace panel are doing (jobs: [(job id, key)]): counts per
    stage as in replace_progress(), Plex counts, bytes saved so far, the files being moved and
    the failed ones with their reason."""
    counts = {"waiting": 0, "moving": 0, "checking": 0, "done": 0, "failed": 0, "cancelled": 0, "unknown": 0}
    plex_counts, moving, failed, saved, unsynced = {"ok": 0, "open": 0, "failed": 0}, [], [], 0, False
    with _RP_LOCK:
        for job_id, key in jobs:
            for where, folder in (("waiting", enc.REPLACE_DIR), ("moving", enc.REPLACE_RUNNING), ("", enc.REPLACE_DONE)):
                job = _rp_job(folder / f"{job_id}.json")      # (in the order a job passes the folders)
                if job:
                    break
            else:                               # its result was deleted ("Delete history data…")
                counts["unknown"] += 1
                continue
            stage = _rp_stage(job[0], where)
            counts[stage] += 1
            state = (job[0].get("plex") or {}).get("state")
            if state:
                plex_counts["ok" if state == "ok" else "open" if state in ("pending", "scanning") else "failed"] += 1
            if job[0].get("sizes"):
                saved += job[0]["sizes"][0] - job[0]["sizes"][1]
            if stage == "moving":
                moving.append(job[0].get("new_name"))
            elif stage == "failed":
                failed.append({"key": key, "name": key.rsplit("/", 1)[-1], "message": _rp_label(job[0], stage)})
            unsynced = unsynced or not where and not job[0].get("synced")
    if unsynced and not counts["waiting"] and not counts["moving"] and not REPLACE_SYNC.locked():
        threading.Thread(target=sync_replaces, daemon=True).start()    # all moved: don't wait for replace_sync_loop()
    return {"total": len(jobs), **counts, "active": bool(counts["waiting"] or counts["moving"] or counts["checking"]),
            "plex": plex_counts if any(plex_counts.values()) else None, "saved": saved, "now": moving, "failures": failed}


PLEX_SYNC = threading.Lock()


def plex_sync():
    """Bring finished replaces into Plex (plex.advance(): one partial scan per folder once its
    replaces have settled, analyze for same-name files, check that Plex lists the new file,
    retry once) and store each job's new Plex state. One that fails becomes a notification."""
    with PLEX_SYNC:
        jobs = enc.plex_open_jobs()
        if not jobs:
            return
        changed = plex.advance(enc.load_config(), [job["plex"] for _, job in jobs])
        events = []
        for i, info in changed.items():
            f, job = jobs[i]
            enc.update_replace_result(f, plex=info)
            if info["state"] in ("failed", "skipped"):
                events.append(("plex_failed", job.get("new_key") or job["key"], plex.note(info), None))
        enc.add_events(events)


def replace_sync_loop():
    """Every 10 s: put the results of finished replace jobs into the database, then into Plex."""
    while True:
        time.sleep(10)
        for step in (sync_replaces, plex_sync):
            try:
                step()
            except Exception as e:              # keep the loop alive
                print(f"{step.__name__} failed: {type(e).__name__}: {e}", file=sys.stderr)


# ─── Notifications ────────────────────────────────────────────────────────────
# event_loop() and the places where things happen store events (enc.add_events); every page
# polls /events (static/notify.js) and shows the new ones as popups.

# kind -> (group in NOTIFY_EVENTS, level, title, link)
EVENT_KINDS = {
    "encode_ok": ("encodes", "success", "Encode finished", "review"),
    "encode_fail": ("encodes", "error", "Encode failed", "history"),
    "run_done": ("runs", "success", "Run finished", "review"),
    "run_interrupted": ("runs", "warn", "Run interrupted", "queue"),
    "replace_done": ("replaces", "success", "Replaced", "history"),
    "replace_failed": ("replaces", "error", "Replace failed", "review"),
    "rename_done": ("replaces", "success", "Language tag fixed", "history"),
    "rename_failed": ("replaces", "error", "Rename failed", "history"),
    "plex_failed": ("replaces", "warn", "Plex not updated", "history"),
    "scan_new": ("scans", "success", "New files found", "files_new"),
    "scan_done": ("scans", "success", "Scan finished", "files"),
    "scan_failed": ("scans", "error", "Scan failed", "library"),
    "offline": ("shares", "warn", "Not reachable", "library"),
    "online": ("shares", "success", "Reachable again", "library"),
    "purge": ("cleanup", "info", "Old originals deleted", "originals"),
    "api_token_expiring": ("api", "warn", "API token expires soon", "api"),
    "api_write": ("api", "info", "Changed through the API", "api"),
}
# Several events of these kinds in one poll become one notification
EVENT_PLURALS = {"encode_ok": "{n} encodes finished", "encode_fail": "{n} encodes failed",
                 "replace_done": "{n} files replaced", "replace_failed": "{n} replaces failed",
                 "rename_done": "{n} files renamed", "rename_failed": "{n} renames failed"}
LEVEL_ORDER = ("info", "success", "warn", "error")
EVENTS_SHOWN_HOURS = 24                         # a page opened later doesn't show older ones


def notify(kind, key=None, detail=None, level=None):
    enc.add_events([(kind, key, detail, level)])


def notify_groups():
    """The groups of NOTIFY_EVENTS (all if it's missing, none for "none")."""
    value = enc.CONFIG.get("NOTIFY_EVENTS")
    return set(EVENT_GROUPS) if value is None else set(value.split()) & set(EVENT_GROUPS)


def notify_seconds():
    try:
        return min(max(int(enc.CONFIG.get("NOTIFY_SECONDS") or 8), 0), 3600)
    except ValueError:
        return 8


_WATCH = {"ready": False, "run": None, "run_start": None, "offline": set(), "loaded": False}


def run_events():
    """Events for a worker run that ended: run.txt disappeared or was rewritten by the next run.
    The watched run is kept in meta (events_run), so a run that ends while the web UI is down
    still gets its summary when it's back."""
    try:
        stamp = enc.RUN_FILE.stat().st_mtime_ns
    except OSError:
        stamp = None
    if not _WATCH["loaded"]:
        saved = json.loads(enc.get_meta("events_run") or "{}")
        _WATCH.update(run=saved.get("run"), run_start=saved.get("start"), loaded=True)
    prev, start = _WATCH["run"], _WATCH["run_start"]
    if stamp != prev:
        _WATCH.update(run=stamp, run_start=enc.run_started() if stamp else None)
        enc.set_meta("events_run", json.dumps({"run": stamp, "start": _WATCH["run_start"]}))
    if prev is None or stamp == prev or not start:
        return []
    if enc.is_paused():                         # "Stop all" on the Status page: the user knows
        return []
    with closing(db()) as con:
        counts = Counter(dict(con.execute("SELECT status, COUNT(*) FROM results WHERE at >= ? GROUP BY status",
                                          (start,))))
    parts = [f"{counts[s]:,} {label}" for s, label in (("OK", "encoded"), ("FAIL", "failed"),
             ("STOPPED", "stopped"), ("MISSING", "missing"), ("EXISTS", "already encoded")) if counts[s]]
    stamp_start = datetime.strptime(start, "%Y-%m-%d %H:%M").timestamp()
    # encode.sh went_offline() or a stopped worker (resumed-shutdown) put the rest back into
    # the queue; the next run may already have taken that batch into processing/
    resumed = [f for d in (enc.QUEUE_DIR, enc.PROC_DIR) if d.exists() for f in d.glob("batch-0-resumed-*.txt")
               if f.stat().st_mtime >= stamp_start]
    requeued = sum(len(enc.read_batch(f)) for f in resumed)
    if requeued:
        files = f"{requeued:,} file{'s' if requeued != 1 else ''} back in the queue"
        if any(f.name.startswith("batch-0-resumed-shutdown-") for f in resumed):
            text = f"The worker was stopped (e.g. a restart of the container). {files}; encoding goes on when it starts again."
        else:
            text = f"A share or the output folder went offline. {files}; encoding goes on once it's back."
        return [("run_interrupted", None, text + (f" Done before: {', '.join(parts)}." if parts else ""), None)]
    if sum(counts.values()) < 2:                # a single file has its own notification
        return []
    return [("run_done", None, ", ".join(parts) + ".", "warn" if counts["FAIL"] else None)]


def event_tick():
    """One round of event_loop()."""
    rows = [("encode_ok" if status == "OK" else "encode_fail", key, None, None)
            for _, status, key in enc.new_results() if status in ("OK", "FAIL")]
    rows += run_events()
    offline = set(offline_now())
    if _WATCH["ready"]:                         # the first round only learns the current state
        rows += [("offline", None, n, None) for n in sorted(offline - _WATCH["offline"])]
        rows += [("online", None, n, None) for n in sorted(_WATCH["offline"] - offline)]
    _WATCH.update(offline=offline, ready=True)
    enc.add_events(rows)


def event_loop():
    """Every 5 s: turn what the worker did (results.tsv, run.txt) and changes in which shares
    are reachable into notifications; once an hour, delete old ones."""
    pruned = 0.0
    while True:
        try:
            enc.apply_config(enc.load_config())
            event_tick()
            enc.settle_pause()                  # end a "Stop all" pause whose files are gone
            warm_folders()
            if time.monotonic() - pruned > 3600:
                enc.prune_events()
                enc.prune_api_log()
                for t in apitokens.warn_expiring(days=7):
                    notify("api_token_expiring", None, f"{t['name']} expires {t['expires'][:10]}; create a new one under Settings → API.")
                pruned = time.monotonic()
        except SystemExit as e:                 # e.g. config.env incomplete: try again later
            print(f"Notifications skipped: {e}", file=sys.stderr)
        except Exception as e:                  # keep the loop alive
            print(f"Notifications failed: {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(5)


def event_url(link):
    if link == "files_new":
        return url_for("files", added="24h")
    if link == "files":
        return url_for("files")
    if link == "library":
        return url_for("settings", section="library")
    if link == "api":
        return url_for("settings", section="api")
    return url_for("status", view=link)


@app.route("/events")
def events():
    """New notifications for static/notify.js: after = the last id the page has seen (none =
    only the newest id, so a fresh page starts now). Several encodes or replaces of one poll
    are merged, groups switched off in NOTIFY_EVENTS are left out."""
    after = request.args.get("after", "")
    since = (datetime.now() - timedelta(hours=EVENTS_SHOWN_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    last, rows = enc.events_after(int(after) if after.isdigit() else None, since)
    groups = notify_groups()
    by_kind = {}
    for ev in rows:
        spec = EVENT_KINDS.get(ev["kind"])
        if spec and spec[0] in groups:
            by_kind.setdefault((ev["kind"], ev["id"] if ev["kind"] not in EVENT_PLURALS else 0), []).append(ev)
    items = []
    for (kind, _), evs in by_kind.items():
        _, level, title, link = EVENT_KINDS[kind]
        level = max((e["level"] or level for e in evs), key=LEVEL_ORDER.index)
        at = datetime.strptime(evs[-1]["at"], "%Y-%m-%d %H:%M:%S").astimezone().isoformat(timespec="seconds")
        item = {"id": evs[-1]["id"], "kind": kind, "level": level, "title": title, "url": event_url(link),
                "at": at, "where": "", "file": "", "text": evs[0]["detail"] or ""}
        if len(evs) > 1:
            names = [entry_parts(e["key"])[1] for e in evs if e["key"]]
            item["title"] = EVENT_PLURALS[kind].format(n=len(evs))
            item["text"] = ", ".join(names[:2]) + (f" and {len(names) - 2:,} more" if len(names) > 2 else "")
        elif evs[0]["key"]:
            item["where"], item["file"] = entry_parts(evs[0]["key"])
        items.append(item)
    items.sort(key=lambda i: i["id"])
    return {"last": last, "seconds": notify_seconds(),
            "errors_stay": (enc.CONFIG.get("NOTIFY_ERRORS_STAY") or "1").strip() != "0", "events": items,
            "nav": nav_state()}


def nav_state():
    """Live state for the page tabs: files awaiting review, the current encode's progress, a running scan."""
    cur = enc.current_progress()
    try:
        pct = float(cur["pct"]) if cur and cur.get("pct") else 0.0 if cur else None
    except ValueError:
        pct = 0.0
    try:
        review = len(awaiting_review())
    except Exception:                           # output folder offline: no badge rather than an error
        review = 0
    scan = scan_view()
    return {"review": review, "pct": pct, "scanning": bool(scan), "scan": scan, "encode": encode_view(cur)}


@app.template_global()
def encode_view(cur=False):
    """The running encode for the sidebar (static/notify.js renderEncode()), or None. Reads only
    the worker's small local files. cur = enc.current_progress() if the caller has it already."""
    cur = enc.current_progress() if cur is False else cur
    if not cur:
        return None
    try:
        pct = min(100.0, max(0.0, float(cur.get("pct") or 0)))
    except ValueError:
        pct = 0.0
    held = bool(cur.get("held_since"))
    file = entry_parts(cur["key"])[1]
    info = [f"{eta_filter(cur['eta'])} left" if cur.get("eta") and not held else "",
            f"{float(cur['fps']):.1f} fps" if cur.get("fps") and not held else ""]
    info = " · ".join(i for i in info if i) or ("Goes on with Continue" if held else "Starting")
    label = f"{'Paused' if held else 'Encoding'} · {cur['i']} of {cur['n']}"
    return {"label": label, "file": file, "pct": pct, "pct_text": f"{pct:.0f} %", "info": info, "held": held,
            "tip": f"{label}: {file} ({info})"}


_SIDE_SHARES = [None, 0.0, []]                  # database version and shares, when computed, rows
SIDE_SHARES_KEEP = 30                           # seconds the rows are kept although the database changed


@app.template_global()
def side_shares():
    """The shares for the sidebar: how many of their files are optimized. One count over the files
    table, repeated only when the database changed and at most every SIDE_SHARES_KEEP seconds
    (notifications and the API log write to the database, too)."""
    if g.get("config_error"):
        return []
    names = {p: enc.SHARE_NAMES.get(p, p) for p in enc.ROOT_CANDIDATES}
    version, now = (enc.db_version(), tuple(names.items())), time.monotonic()
    old = _SIDE_SHARES[0]
    if old and old[1] == version[1] and (old == version or now - _SIDE_SHARES[1] < SIDE_SHARES_KEEP):
        return _SIDE_SHARES[2]
    with closing(db()) as con:
        counts = {r[0]: r[1:] for r in con.execute(
            "SELECT substr(key, 1, instr(key, '/') - 1), COUNT(*), SUM(status IS 'h265'), "
            "SUM(status IS NOT 'h265' AND video_codec IS NULL), COALESCE(SUM(size), 0) FROM files GROUP BY 1")}
    rows = []
    for prefix, name in names.items():
        total, good, unknown, size = counts.get(prefix, (0, 0, 0, 0))
        rows.append({"path": prefix, "name": name, "good": good, "unknown": unknown, "other": total - good - unknown,
                     "pct": good * 100 // total if total else None,
                     "title": f"{name}: {good:,} of {total:,} files optimized, {fmt_size(size)}" if total
                              else f"{name}: not scanned yet"})
    rows.sort(key=lambda r: natural(r["name"]))
    _SIDE_SHARES[:] = [version, now, rows]
    return rows


def path_summary(path):
    """'3 files: 2 optimized, 1 offered' for the files of one file or folder."""
    with closing(db()) as con:
        counts = Counter(dict(con.execute(
            "SELECT status, COUNT(*) FROM files WHERE key = ? OR (key >= ? AND key < ?) GROUP BY status",
            (path, path + "/", path + "0"))))
    total = sum(counts.values())
    if not total:
        return "no video files found (removed from the list if they were there before)"
    parts = [f"{n:,} {enc.STATUS_LABELS.get(st, st).lower()}" for st, n in counts.most_common()]
    return f"{total:,} file{'s' if total != 1 else ''}: " + ", ".join(parts)


def run_scan(only=None, force=False, path=None):
    try:
        enc.apply_config(enc.load_config())
        s = enc.scan(enc.load_state(), only=only, force=force, path=path)
        if path:
            SCAN.update(error=None, summary=f"{SCAN['label']}: {path_summary(path)}")
        else:
            SCAN.update(error=None, summary=f"{SCAN['label']}: {s['videos_total']:,} videos in the library, "
                                            f"{s['already_h265']:,} already optimized, {len(s['offer']):,} offered")
            new = sum(1 for o in s["offer"] if o["hint"] == "🆕")
            if new:
                notify("scan_new", None, f"{new:,} new file{'s' if new != 1 else ''} offered for encoding.")
            elif not SCAN.get("auto"):
                offered = len(s["offer"])
                notify("scan_done", None, f"{offered:,} file{'s' if offered != 1 else ''} offered, none of them new."
                       if offered else "Nothing new to encode.")
    except SystemExit as e:
        SCAN.update(error=str(e), summary=None)
    except Exception as e:                      # show errors in the UI instead of swallowing them
        SCAN.update(error=f"{type(e).__name__}: {e}", summary=None)
    finally:
        if SCAN["error"] and not path:
            notify("scan_failed", None, SCAN["error"])
        SCAN.update(running=False, finished=enc.now_str())

# ─── Requests ─────────────────────────────────────────────────────────────────


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def uid(prefix="id"):
    """A page-unique element id: a counter per request plus a random part per request, so
    parts of the page loaded later (folder levels, list pages) don't repeat an id."""
    n = g.get("_uid", 0) + 1
    g._uid = n
    if "_uid_tag" not in g:
        g._uid_tag = secrets.token_hex(3)
    return f"{prefix}-{g._uid_tag}-{n}"


app.jinja_env.globals.update(csrf_token=csrf_token, scan_state=SCAN, scan_view=scan_view, now=datetime.now, uid=uid,
                             app_version=enc.__version__)


# Reachable without a login: what the login pages themselves need, the Docker health check and
# the installable app's files (none of them shows any data)
PUBLIC_ENDPOINTS = {"static", "health", "manifest", "service_worker", "offline", "login", "setup", "logout",
                    "login_mfa", "oidc_start", "oidc_callback"}


SELECTION_ENDPOINTS = {"queue", "replace_list", "replace_list_start", "rename_preview", "rename_bulk", "files_selection"}


@app.before_request
def before():
    g.config_error = None
    try:
        enc.apply_config(enc.load_config())
    except SystemExit as e:
        g.config_error = str(e)
    if request.path.startswith(api.bp.url_prefix + "/") or request.path == api.bp.url_prefix:
        return                                  # the API: tokens only, no session, no CSRF (api.authenticate)
    app.permanent_session_lifetime = timedelta(days=session_days() or 1)   # also checked when a cookie is read
    if request.endpoint not in PUBLIC_ENDPOINTS and not signed_in():
        return login_required()
    if request.endpoint in SELECTION_ENDPOINTS:   # signed in: many ticked files (MAX_CONTENT_LENGTH still applies)
        request.max_form_parts, request.max_form_memory_size = 50_000, app.config["MAX_CONTENT_LENGTH"]
    if request.method == "POST":
        sent, expected = request.form.get("csrf", ""), session.get("csrf", "")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Invalid form token. Reload the page and try again.")


# ─── Login ────────────────────────────────────────────────────────────────────
# Two sign-in methods: the password account (auth.py, auth.json in the data folder) and single
# sign-on with OpenID Connect (oidc.py). A session records its method; it counts while that method
# is still offered, its generation matches auth.json's (a new password or "Sign out everywhere"
# raises it) and, for a password session, its user is the account's, for single sign-on, the
# provider and client are still the configured ones.

def setting(key):
    """A login setting: the environment variable of the same name wins (env=True settings),
    else config.env, else the setting's default."""
    if key in ENV_OVERRIDES and key in os.environ:
        return os.environ[key].strip()
    value = enc.CONFIG.get(key)
    return (value if value is not None else SETTINGS[key]["default"] or "").strip()


def oidc_config():
    return {"enabled": setting("AUTH_OIDC_ENABLED") == "1", "name": setting("AUTH_OIDC_NAME") or "single sign-on",
            "issuer": setting("AUTH_OIDC_ISSUER").rstrip("/"), "client_id": setting("AUTH_OIDC_CLIENT_ID"),
            "client_secret": setting("AUTH_OIDC_CLIENT_SECRET"), "scopes": setting("AUTH_OIDC_SCOPES") or "openid",
            "users": setting("AUTH_OIDC_ALLOWED_USERS").split(), "groups": setting("AUTH_OIDC_ALLOWED_GROUPS").split()}


def oidc_policy(cfg):
    """Fingerprint of the single sign-on settings a session depends on: changing the provider,
    client or who may sign in ends the sessions made with the old ones."""
    raw = "\n".join([cfg["issuer"], cfg["client_id"], " ".join(sorted(cfg["users"])), " ".join(sorted(cfg["groups"]))])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def oidc_ready(cfg=None):
    """Single sign-on is turned on and complete enough to offer the button."""
    cfg = cfg or oidc_config()
    return (cfg["enabled"] and bool(cfg["issuer"]) and bool(cfg["client_id"]) and bool(cfg["users"] or cfg["groups"])
            and "openid" in cfg["scopes"].split() and not oidc.issuer_problem(cfg["issuer"]))


def other_sign_in_methods():
    """Sign-in methods besides the password that are set up and have worked at least once."""
    cfg = oidc_config()
    return ["oidc"] if oidc_ready(cfg) and auth.oidc_verified(cfg["issuer"], cfg["client_id"]) else []


_WARNED = set()


def password_login():
    """Whether the password login is offered: AUTH_PASSWORD_LOGIN from the environment (1 on, 0
    off) or the settings, but never off while no other method works (no lock-out)."""
    wanted = setting("AUTH_PASSWORD_LOGIN") != "0"
    if wanted or other_sign_in_methods():
        return wanted
    if "password" not in _WARNED:
        _WARNED.add("password")
        print("AUTH_PASSWORD_LOGIN is 0, but single sign-on isn't set up or hasn't worked yet: "
              "the password login stays on.", file=sys.stderr, flush=True)
    return True


def needs_setup():
    """No account yet while the password login is on: only the setup page (or single sign-on) is offered."""
    return password_login() and auth.account() is None


def redirect_uri():
    return setting("AUTH_OIDC_REDIRECT_URL") or url_for("oidc_callback", _external=True)


def session_days():
    try:
        return max(0, int((enc.CONFIG.get("AUTH_SESSION_DAYS") or "30").strip()))
    except ValueError:
        return 30


def signed_in():
    if session.get("auth_gen") != auth.generation():
        return False
    if session.get("auth_method") == "oidc":
        cfg = oidc_config()
        return oidc_ready(cfg) and session.get("auth_policy") == oidc_policy(cfg)
    acc = auth.account()
    return bool(acc) and password_login() and session.get("auth_user") == acc["user"]


def wants_page():
    """True for a page the browser navigates to, False for the pages' own background requests."""
    mode = request.headers.get("Sec-Fetch-Mode")
    if mode:
        return mode == "navigate"
    return request.method == "GET" and "text/html" in request.headers.get("Accept", "")


def login_required():
    """Not signed in: pages go to the login (or the setup page while there is no account) and come
    back afterwards; background requests get 401, and static/session.js opens the login."""
    target = url_for("setup") if needs_setup() else url_for("login")
    if wants_page():
        nxt = request.full_path.rstrip("?") if request.method == "GET" else ""
        return redirect(target + ("?" + urllib.parse.urlencode({"next": nxt}) if nxt and nxt != "/" else ""))
    resp = app.response_class(json.dumps({"error": "login", "login": target}), status=401, mimetype="application/json")
    resp.headers["X-Login"] = target
    return resp


def start_session(user, remember, method="password", **extra):
    """A fresh session (nothing of the session before it carries over)."""
    session.clear()
    days = session_days()
    session.permanent = bool(remember and days)
    session.update(auth_user=user, auth_method=method, auth_gen=auth.generation(), auth_at=time.time(),
                   csrf=secrets.token_urlsafe(32), **extra)


def client():
    return request.remote_addr or "?"


def throttled():
    """The message for a client that has to wait before the next attempt, or None."""
    wait = auth.wait_seconds(client())
    return f"Too many failed attempts. Try again in {auth.describe_wait(wait)}." if wait else None


def local_next(default):
    """The ?next= page to return to after signing in: only paths on this site."""
    nxt = request.values.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return default


_ANNOUNCED = set()


def announce_setup_code():
    """Write the setup code to the log (stderr: docker compose logs, logs/webui.log natively), once
    per code and process."""
    code = auth.setup_code()
    if code not in _ANNOUNCED:
        _ANNOUNCED.add(code)
        print(f"No account yet. Open the web UI and create one with the setup code {code} "
              f"(also in {auth.SETUP_CODE_FILE}).", file=sys.stderr, flush=True)
    return code


@app.route("/login", methods=["GET", "POST"])
def login():
    if needs_setup():
        return redirect(url_for("setup", next=request.args.get("next") or None))
    if signed_in():
        return redirect(local_next(url_for("status")))
    error = session.pop("login_error", None)
    if request.method == "POST" and not password_login():
        error = "Password login is turned off."
    elif request.method == "POST":
        error = throttled()
        if not error:
            password = request.form.get("password", "")
            acc = auth.verify(request.form.get("user", ""), password)
            if acc:
                auth.succeeded(client())
                if auth.needs_rehash():
                    auth.rehash(password)
                    acc = auth.account()
                if auth.mfa():                  # second step: the code from the authenticator app
                    session.clear()
                    session.update(mfa_pending={"user": acc["user"], "gen": auth.generation(), "at": time.time(),
                                                "remember": bool(request.form.get("remember")), "next": local_next("")},
                                   csrf=secrets.token_urlsafe(32))
                    return redirect(url_for("login_mfa"))
                start_session(acc["user"], request.form.get("remember"))
                return redirect(local_next(url_for("status")))
            auth.failed(client())
            error = throttled() or "Wrong user name or password."
    return render_template("login.html", mode="login", error=error, user=request.form.get("user", ""),
                           remember=request.method == "GET" or bool(request.form.get("remember")),
                           days=session_days(), password_login=password_login(), sso=sso_button(),
                           next=local_next("")), 401 if error else 200


MFA_PENDING_TTL = 300                           # seconds between the password and the code


@app.route("/login/code", methods=["GET", "POST"])
def login_mfa():
    """Second sign-in step for an account with two-factor authentication."""
    pending = session.get("mfa_pending")
    acc = auth.account()
    if (not pending or not acc or pending.get("user") != acc["user"] or pending.get("gen") != auth.generation()
            or time.time() - pending.get("at", 0) > MFA_PENDING_TTL or not auth.mfa() or not password_login()):
        session.pop("mfa_pending", None)
        if pending:
            session["login_error"] = "The sign-in took too long. Enter your password again."
        return redirect(url_for("login"))
    error = None
    if request.method == "POST":
        error = throttled()
        if not error:
            kind = auth.check_mfa(request.form.get("code", ""))
            if kind:
                auth.succeeded(client())
                start_session(acc["user"], pending.get("remember"))
                if kind == "recovery":
                    left = auth.recovery_left()
                    flash(f"Signed in with a recovery code; {left} left. "
                          + ("Set up new ones under Settings → Login & security." if left < 4 else ""), "warn" if left < 4 else "ok")
                return redirect(pending.get("next") or url_for("status"))
            auth.failed(client())
            error = throttled() or "That code isn't right (or was already used). Enter the current code from your app."
    return render_template("login.html", mode="mfa", error=error, next=""), 401 if error else 200


def sso_button():
    """Label of the single sign-on button, or None when it isn't offered."""
    cfg = oidc_config()
    return f"Sign in with {cfg['name']}" if oidc_ready(cfg) else None


def sso_failed(message):
    print(f"Single sign-on failed: {message}", file=sys.stderr, flush=True)
    session["login_error"] = message
    return redirect(url_for("login"))


@app.route("/login/oidc")
def oidc_start():
    """Send the browser to the provider's sign-in page (OpenID Connect, code flow with PKCE)."""
    cfg = oidc_config()
    if not oidc_ready(cfg):
        return sso_failed("Single sign-on isn't set up.")
    try:
        state, url = oidc.start(cfg, redirect_uri(), local_next(""))
    except oidc.OIDCError as e:
        return sso_failed(str(e))
    session["oidc_state"] = state                # ties the answer to this browser
    return redirect(url)


@app.route("/login/oidc/callback")
def oidc_callback():
    cfg = oidc_config()
    state = request.args.get("state", "")
    expected = session.pop("oidc_state", "")
    if not oidc_ready(cfg):
        return sso_failed("Single sign-on isn't set up.")
    if not expected or not secrets.compare_digest(state, expected):
        return sso_failed("This sign-in didn't start in this browser, or it was already used. Start it again.")
    if request.args.get("error"):
        detail = request.args.get("error_description") or request.args["error"]
        return sso_failed(f"The provider didn't sign you in: {detail[:200]}")
    try:
        claims, nxt = oidc.finish(cfg, state, request.args.get("code", ""))
    except oidc.OIDCError as e:
        return sso_failed(str(e))
    name = oidc.display_name(claims)
    if not oidc.allowed(claims, cfg["users"], cfg["groups"]):
        print(f"Single sign-on: {name} isn't among the allowed users or groups.", file=sys.stderr, flush=True)
        session["login_error"] = f"{name} may not use Handlebreaks: ask its owner to add you to the allowed users or groups."
        return redirect(url_for("login"))
    auth.record_oidc(cfg["issuer"], cfg["client_id"])
    start_session(name, True, "oidc", auth_policy=oidc_policy(cfg), auth_sub=str(claims["sub"]))
    return redirect(nxt or url_for("status"))


@app.route("/setup", methods=["GET", "POST"])
def setup():
    """Create the account while there is none, unlocked by the setup code from the log."""
    if not needs_setup():
        return redirect(url_for("login"))
    announce_setup_code()
    error, form = None, request.form
    if request.method == "POST":
        error = throttled()
        if not error and not auth.setup_code_ok(form.get("code")):
            auth.failed(client())
            error = throttled() or "That isn't the setup code. It is in the web UI's log and in the file named below."
        error = error or auth.user_problem(form.get("user")) or auth.password_problem(form.get("password", ""), form.get("confirm", ""))
        if not error:
            auth.succeeded(client())
            auth.set_account(form["user"], form["password"])
            start_session(auth.account()["user"], True)
            flash(f"Account {auth.account()['user']} created. You're signed in.", "ok")
            return redirect(local_next(url_for("status")))
    return render_template("login.html", mode="setup", error=error, user=form.get("user", ""),
                           code=form.get("code", ""), code_file=auth.SETUP_CODE_FILE, in_docker=Path("/.dockerenv").exists(),
                           sso=sso_button(), next=local_next("")), 400 if error else 200


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You're signed out.", "ok")
    return redirect(url_for("login"))


def security_context():
    acc = auth.account() or {}
    cfg = oidc_config()
    return {"user": acc.get("user"), "changed": acc.get("changed"), "days": session_days(),
            "remembered": session.permanent, "method": acc.get("hash", "").split(":")[0],
            "session_user": session.get("auth_user"), "session_method": session.get("auth_method", "password"),
            "provider": cfg["name"], "redirect_uri": redirect_uri(), "password_login": password_login(),
            "oidc_ready": oidc_ready(cfg), "oidc_verified": auth.oidc_verified(cfg["issuer"], cfg["client_id"]),
            "mfa": auth.mfa(), "recovery_left": auth.recovery_left(), "mfa_setup": mfa_setup_context(acc),
            "recovery_codes": session.pop("mfa_recovery_show", None)}


def qr_svg(text):
    """The QR code of text as inline SVG (black on white, so every camera reads it), or None
    without the segno package (the page then shows only the key)."""
    try:
        import segno
    except ImportError:
        return None
    # viewBox instead of a fixed size, so the code scales with its box (CSS) instead of being cut off
    return Markup(segno.make(text, error="m").svg_inline(scale=5, border=3, dark="#000", light="#fff", omitsize=True,
                                                          title="QR code for the authenticator app"))


def mfa_setup_context(acc):
    """The secret being set up (kept in the session until it's confirmed), with its QR code."""
    secret = session.get("mfa_new")
    if not secret or not acc:
        return None
    uri = auth.otpauth_uri(secret, acc["user"])
    return {"key": auth.format_secret(secret), "uri": uri, "qr": qr_svg(uri)}


def password_and_code(form, need_code=True):
    """Checks for changing two-factor: the current password and (when on) a current code."""
    if throttled():
        return throttled()
    if not auth.check_password(form.get("current", "")):
        auth.failed(client())
        return "The current password is wrong. Nothing was changed."
    if need_code and not auth.check_mfa(form.get("code", "")):
        auth.failed(client())
        return "That code isn't right. Nothing was changed."
    auth.succeeded(client())
    return None


@app.route("/settings/security/mfa/start", methods=["POST"])
def security_mfa_start():
    if not auth.account():
        return security_done("Two-factor authentication needs a password account.", "error")
    session["mfa_new"] = auth.new_mfa_secret()
    return redirect(url_for("settings", section="security") + "#mfa")


@app.route("/settings/security/mfa/cancel", methods=["POST"])
def security_mfa_cancel():
    session.pop("mfa_new", None)
    return redirect(url_for("settings", section="security"))


@app.route("/settings/security/mfa/confirm", methods=["POST"])
def security_mfa_confirm():
    """Turn two-factor on once the app shows the right code; shows the recovery codes once."""
    secret = session.get("mfa_new")
    if not secret or not auth.account():
        return security_done("Start the setup again.", "error")
    problem = password_and_code(request.form, need_code=False)
    if problem:
        return security_done(problem, "error")
    step = auth.code_step(secret, request.form.get("code", ""))
    if step is None:
        auth.failed(client())
        flash("That code doesn't match. Check that the app added the key correctly and that the clocks are right, "
              "then enter the current code.", "error")
        return redirect(url_for("settings", section="security") + "#mfa")
    codes = auth.new_recovery_codes()
    session["auth_gen"] = auth.enable_mfa(secret, step, codes)
    session.pop("mfa_new", None)
    session["mfa_recovery_show"] = codes
    return security_done("Two-factor authentication is on. Every other device has to sign in again.")


@app.route("/settings/security/mfa/recovery", methods=["POST"])
def security_mfa_recovery():
    problem = password_and_code(request.form)
    if problem:
        return security_done(problem, "error")
    codes = auth.new_recovery_codes()
    auth.new_recovery(codes)
    session["mfa_recovery_show"] = codes
    return security_done("New recovery codes: the old ones no longer work.")


@app.route("/settings/security/mfa/disable", methods=["POST"])
def security_mfa_disable():
    problem = password_and_code(request.form)
    if problem:
        return security_done(problem, "error")
    auth.disable_mfa()
    return security_done("Two-factor authentication is off.")


def security_done(message, kind="ok"):
    flash(message, kind)
    return redirect(url_for("settings", section="security"))


@app.route("/settings/security/account", methods=["POST"])
def security_account():
    """Change the user name and/or the password; both need the current password. Without an
    account (single sign-on only), a signed-in user can create one."""
    form = request.form
    if throttled():
        return security_done(throttled(), "error")
    if auth.account() is None:
        user = form.get("user", "").strip()
        problem = auth.user_problem(user) or auth.password_problem(form.get("password", ""), form.get("confirm", ""))
        if problem:
            return security_done(problem + " Nothing was changed.", "error")
        gen = auth.set_account(user, form["password"])
        session["auth_gen"] = gen
        return security_done(f"Password account {user} created. Every other device has to sign in again.")
    if not auth.check_password(form.get("current", "")):
        auth.failed(client())
        return security_done("The current password is wrong. Nothing was changed.", "error")
    auth.succeeded(client())
    user = form.get("user", "").strip() or auth.account()["user"]
    new = form.get("password", "")
    problem = auth.user_problem(user) or (auth.password_problem(new, form.get("confirm", "")) if new or form.get("confirm") else None)
    if problem:
        return security_done(problem + " Nothing was changed.", "error")
    gen = auth.set_account(user, new or None)
    session["auth_gen"] = gen                   # this device stays signed in
    if session.get("auth_method", "password") == "password":
        session["auth_user"] = user
    if new:
        return security_done("Password changed. Every other device has to sign in again.")
    return security_done(f"User name changed to {user}.")


@app.route("/settings/security/signout", methods=["POST"])
def security_signout_others():
    session["auth_gen"] = auth.bump_generation()
    return security_done("Every other device and browser is signed out.")


@app.after_request
def compress(resp):
    """gzip larger HTML/JSON responses (a big folder level is ~1 MB of repetitive HTML)."""
    if (resp.direct_passthrough or not 200 <= resp.status_code < 300 or resp.headers.get("Content-Encoding")
            or "gzip" not in request.headers.get("Accept-Encoding", "")
            or resp.mimetype not in ("text/html", "application/json")):
        return resp
    data = resp.get_data()
    if len(data) < 2048:
        return resp
    resp.set_data(gzip.compress(data, compresslevel=5))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


_DISK = [0.0, None, None]                       # [checked at, config, result] for disk_view()
DISK_LOW = 0.10                                 # a disk with less free space than this share is marked


def disk_view():
    """Free space of the disks with the shares and the output folder (enc.disk_space()) for
    the Files and Stats cards, read at most every 60 s: {"free", "total", "used_pct", "low",
    "disks": [{"label", "names", "free", "total", "low"}], "at"}, or None if no place could be read. free and
    total add up the disks. at is set when the numbers come from the worker's
    logs/disk-space.json (the time it wrote them), because this process couldn't read them."""
    key = (tuple(sorted((p, tuple(c)) for p, c in enc.ROOT_CANDIDATES.items())), tuple(enc.ENCODED_CANDIDATES))
    if time.monotonic() - _DISK[0] > 60 or _DISK[1] != key:
        disks, at = enc.disk_space(), None
        if not disks:                           # e.g. Docker Desktop: what the worker on the host saw
            pub = enc.published_disk_space()
            if pub:
                disks, at = pub["disks"], pub["at"]
        view = None
        if disks:
            free, total = sum(d["free"] for d in disks), sum(d["total"] for d in disks)
            rows = [{"label": ", ".join(d["names"]), "names": d["names"], "free": d["free"], "total": d["total"],
                     "low": d["total"] > 0 and d["free"] < d["total"] * DISK_LOW} for d in disks]
            view = {"free": free, "total": total, "used_pct": (total - free) / total * 100 if total else 0,
                    "low": any(r["low"] for r in rows), "disks": rows, "at": at}
        _DISK[:] = [time.monotonic(), key, view]
    return _DISK[2]


_OFFLINE = [0.0, []]                            # [checked at, names] for offline_now()


def offline_now():
    """Shares and output folder that aren't reachable (enc.offline_shares()), checked at most
    every 30 s so pages don't touch every share on each request."""
    if time.monotonic() - _OFFLINE[0] > 30:
        _OFFLINE[:] = [time.monotonic(), enc.offline_shares()]
    return _OFFLINE[1]


@app.context_processor
def inject():
    offline = [] if g.get("config_error") else offline_now()
    wait = None if g.get("config_error") else enc.worker_wait()
    if wait and wait["kind"] == "offline" and wait["name"] in offline:
        wait = None                             # the "Not reachable" banner already says it
    return {"config_error": g.get("config_error"), "offline": offline, "worker_wait": wait,
            "date_format": date_format(), "ui": appearance(),
            "keep_originals": (enc.CONFIG.get("KEEP_ORIGINALS") or "1").strip() != "0",
            "rename_languages": enc.languages_on(),
            "in_docker": Path("/.dockerenv").exists(), "account_user": session.get("auth_user")}


# Display names for ffprobe codec names; anything else is shown in upper case
CODEC_NAMES = {
    "hevc": "H.265 (HEVC)", "av1": "AV1", "vvc": "H.266 (VVC)", "h264": "H.264 (AVC)",
    "mpeg4": "MPEG-4 Part 2", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "vc1": "VC-1",
    "vp9": "VP9", "vp8": "VP8", "wmv3": "WMV 9", "wmv2": "WMV 8", "msmpeg4v3": "MS MPEG-4 v3",
    "mjpeg": "Motion JPEG",
}
UNKNOWN_CODEC = "unknown"                       # filter value for files without probe data


@app.template_filter("eta")
def eta_filter(eta):
    """HandBrake's "00h07m12s" as "7 min" or "1 h 5 min" (static/status.js etaText() does the same)."""
    secs = enc.eta_seconds(eta)
    if secs is None:
        return eta or "–"
    mins = round(secs / 60)
    if mins < 1:
        return "under 1 min"
    return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"


@app.template_filter("codec_name")
def codec_name(c):
    if not c or c == UNKNOWN_CODEC:
        return "Not probed"
    return CODEC_NAMES.get(c, c.upper())


# Shorter names for phones, where the codec shares a line with resolution, bitrate, size and status
CODEC_SHORT = {"hevc": "HEVC", "vvc": "VVC", "h264": "AVC", "mpeg4": "MPEG-4", "msmpeg4v3": "MS MPEG-4", "mjpeg": "MJPEG"}


@app.template_filter("codec_label")
def codec_label(c):
    """The codec name, plus its short form for phones where there is one (CSS shows one of them)."""
    name = codec_name(c)
    short = CODEC_SHORT.get(c)
    if not short:
        return name
    return Markup('<span class="long-label">{}</span><span class="short-label">{}</span>').format(name, short)


@app.template_global()
def codec_class(c):
    """good = optimized codec (green), other = everything else (orange), unknown = not probed."""
    if not c or c == UNKNOWN_CODEC:
        return "unknown"
    return "good" if c in enc.OPTIMIZED_CODECS else "other"


@app.template_filter("res_label")
def res_label(width, height=None):
    """Short resolution class of a video ("1080p", "4K", "SD"), from its width first (cropped
    films are less high than their class) and its height; None without probe data."""
    if not width:
        return None
    h = height or 0
    for name, w, hh in (("4K", 3200, 1800), ("1440p", 2200, 1300), ("1080p", 1700, 900), ("720p", 1100, 650),
                        ("576p", 900, 540), ("480p", 600, 400)):
        if width >= w or h >= hh:
            return name
    return "SD"


def to_datetime(value):
    """Stored time ("YYYY-MM-DD HH:MM", in the server's local time) or datetime -> aware datetime."""
    if isinstance(value, datetime):
        return value.astimezone()
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M").astimezone()
    except (TypeError, ValueError):
        return None


@app.template_filter("localtime")
def localtime(value):
    """A <time> element with the UTC offset; static/time.js shows it in the viewer's time zone
    (the server, e.g. a Docker container, may run in another zone such as UTC)."""
    dt = to_datetime(value)
    if dt is None:
        return value or "–"
    return Markup('<time datetime="{}">{}</time>').format(dt.isoformat(timespec="minutes"),
                                                          dt.strftime(DATE_FORMATS[date_format()] + " %H:%M"))


@app.template_filter("added")
def added_time(epoch):
    """Date added (epoch seconds) as a <time>, like the localtime filter."""
    if not epoch:
        return "–"
    dt = datetime.fromtimestamp(epoch).astimezone()
    return Markup('<time datetime="{}">{}</time>').format(
        dt.isoformat(timespec="minutes"), dt.strftime(DATE_FORMATS[date_format()] + " %H:%M"))


@app.template_filter("wbr")
def word_breaks(name):
    """A file name with line-break opportunities after . _ - and before ›, so long release
    names wrap at their separators instead of in the middle of a word."""
    text = str(escape(name or ""))
    return Markup(re.sub(r"([._\-]|&gt;|›)(?=\S)", r"\1<wbr>", text))


@app.template_filter("count")
def fmt_count(n):
    return f"{n:,}"


@app.template_filter("size")
def fmt_size(n):
    if n is None:
        return "–"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


@app.template_filter("bitrate")
def fmt_bitrate(b):
    return f"{b / 1e6:.1f} Mbit/s" if b else "–"


@app.template_filter("mbit")
def fmt_mbit(b):
    """Bitrate in Mbit/s without the unit (phones write "9.9 → 2.6 Mb/s")."""
    return f"{b / 1e6:.1f}"


@app.template_filter("duration")
def fmt_duration(s):
    if not s:
        return "–"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d} h"


@app.route("/health")
def health():
    return "ok"


# ─── Installable app (PWA) ────────────────────────────────────────────────────
# Static URLs carry a version (?v=), so neither the browser nor the service worker keeps old CSS or
# JS after an update; the newest file time covers local changes without a version bump.
STATIC_V = enc.__version__ + "-" + format(int(max(f.stat().st_mtime for f in Path(app.static_folder).rglob("*")
                                                  if f.is_file())), "x")
APP_COLOR = "#0b0b0c"                           # dark page: splash screen and the manifest's bar color


@app.url_defaults
def static_version(endpoint, values):
    if endpoint == "static":
        values.setdefault("v", STATIC_V)


@app.after_request
def static_cache(resp):
    """Static files requested with the current ?v= never change under that URL, so the browser may
    keep them without asking again on every page (over plain http, e.g. a LAN or Tailscale address,
    the service worker that would otherwise hold them isn't allowed to run). Other static URLs
    (without ?v=, or an old version) are still checked with the server each time."""
    if request.endpoint == "static" and resp.status_code == 200 and request.args.get("v") == STATIC_V:
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


def no_cache(resp):
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    def icon(name, size, purpose="any"):
        return {"src": url_for("static", filename=f"icons/{name}"), "sizes": f"{size}x{size}",
                "type": "image/png", "purpose": purpose}
    small = [icon("icon-192.png", 192)]
    data = {
        "id": url_for("index"), "name": "Handlebreaks", "short_name": "Handlebreaks",
        "description": "Re-encode a Plex library to H.265 with HandBrakeCLI",
        "start_url": url_for("status"), "scope": url_for("index"), "display": "standalone",
        "background_color": APP_COLOR, "theme_color": APP_COLOR,
        "icons": [*small, icon("icon-512.png", 512), icon("icon-maskable-512.png", 512, "maskable"),
                  icon("icon-monochrome-512.png", 512, "monochrome")],
        "shortcuts": [{"name": "Status", "url": url_for("status"), "icons": small},
                      {"name": "Awaiting review", "url": url_for("status", view="review"), "icons": small},
                      {"name": "Files", "url": url_for("files"), "icons": small}],
    }
    return no_cache(Response(json.dumps(data), mimetype="application/manifest+json"))


@app.route("/sw.js")
def service_worker():
    """The service worker sits at the top so its scope covers every page (also under a proxy's subpath)."""
    assets = [url_for("static", filename=f) for f in ("style.css", "theme-retro.css", "theme-millennium.css", "favicon.svg", "theme.js")]
    body = render_template("sw.js", cache=f"handlebreaks-{STATIC_V}", offline=url_for("offline"), assets=assets,
                           static=url_for("static", filename="", v=None))
    return no_cache(Response(body, mimetype="text/javascript"))


@app.route("/offline")
def offline():
    """Shown by the service worker when the server can't be reached; it reloads once the server answers."""
    return render_template("offline.html")


@app.route("/")
def index():
    return redirect(url_for("files"))


# ─── Files: folder tree, loaded one level at a time ───────────────────────────
# Large libraries have tens of thousands of files, so the page never renders them
# all: it shows the top folders, and each folder's content is fetched when opened.

PAGE_SIZE = 200                                 # files per "Show more" step
STARTED = time.time()                           # part of the folder cache version: a restart or update clears it
FOLDER_PAGE = 100                               # subfolders per "Show more folders" step


_CACHE = {}


def cached(name, version, compute):
    """compute() once per version (e.g. enc.db_version()); repeated page views are free."""
    hit = _CACHE.get(name)
    if hit and hit[0] == version:
        return hit[1]
    value = compute()
    _CACHE[name] = (version, value)
    return value


def natural(name):
    """Sort key that orders "Season 2" before "Season 10"."""
    return [int(t) if t.isdecimal() else t.lower() for t in re.split(r"(\d+)", name)]


CODEC_GROUPS = {"group:good": "Optimized", "group:other": "Not optimized"}


# Date added filters: each is a range "newer than N and/or older than M", written as a spec
# "<newer>-<older>" with a number and a unit each ("24h" = newer than 24 hours, "3m-1m" = 1 to
# 3 months ago, "-1y" = older than a year). The spec is the value in URLs, so links keep working
# when a filter is renamed or deleted. The list (ADDED_FILTERS in config.env, "label=spec"
# pairs separated by ";") is edited under Settings -> Pages; "custom" is a date range.
ADDED_UNITS = {"h": ("hour", "hours"), "d": ("day", "days"), "w": ("week", "weeks"),
               "m": ("month", "months"), "y": ("year", "years")}
DEFAULT_ADDED_FILTERS = "Last 24 hours=24h;Last 7 days=7d;Last 30 days=30d"
SPEC_RE = re.compile(r"(?:(\d{1,4})([hdwmy]))?(?:-(?:(\d{1,4})([hdwmy]))?)?")


def parse_spec(spec):
    """"3m-1m" -> ((3, "m"), (1, "m")); a missing side is None. None if invalid, empty or
    the newer bound isn't before the older one."""
    m = SPEC_RE.fullmatch((spec or "").strip())
    if not m or not (m.group(1) or m.group(3)):
        return None
    newer = (int(m.group(1)), m.group(2)) if m.group(1) else None
    older = (int(m.group(3)), m.group(4)) if m.group(3) else None
    if (newer and not newer[0]) or (older and not older[0]):
        return None
    if newer and older and ago(*newer) >= ago(*older):
        return None
    return newer, older


def make_spec(newer, older):
    """Canonical spec of (n, unit) pairs: "24h", "-1y", "3m-1m"."""
    part = lambda b: f"{b[0]}{b[1]}" if b else ""
    return part(newer) + (f"-{part(older)}" if older else "")


def ago(n, unit, now=None):
    """The moment n units before now (months and years by the calendar)."""
    now = now or datetime.now()
    if unit in ("m", "y"):
        months = now.year * 12 + now.month - 1 - (n * 12 if unit == "y" else n)
        year, month = divmod(months, 12)
        month += 1
        last = (datetime(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
        return now.replace(year=year, month=month, day=min(now.day, last))
    return now - timedelta(hours=n) * {"h": 1, "d": 24, "w": 168}[unit]


def amount(b):
    return f"{b[0]} {ADDED_UNITS[b[1]][b[0] != 1]}"


def spec_label(spec):
    """Generated label of a spec: "Last 7 days", "1 month to 3 months ago", "Older than 1 year"."""
    newer, older = parse_spec(spec) or (None, None)
    if newer and older:
        return (f"{older[0]} to {amount(newer)} ago" if older[1] == newer[1]
                else f"{amount(older)} to {amount(newer)} ago")
    if newer:
        return f"Last {amount(newer)}" if newer[0] != 1 else f"Last {ADDED_UNITS[newer[1]][0]}"
    if older:
        return f"Older than {amount(older)}"
    return spec


def added_filters(value=None):
    """The configured date added filters as [(spec, label)], in their order; invalid entries
    are left out. value: an ADDED_FILTERS string (default: config.env, missing = the built-in
    three, empty = none)."""
    if value is None:
        value = enc.CONFIG.get("ADDED_FILTERS")
        value = DEFAULT_ADDED_FILTERS if value is None else value
    out = {}
    for item in value.split(";"):
        label, _, spec = item.rpartition("=")
        parsed = parse_spec(spec)
        if parsed:
            spec = make_spec(*parsed)
            out.setdefault(spec, label.strip() or spec_label(spec))
    return list(out.items())


def added_label(spec):
    """Label of a spec: the configured one, else a generated one (links from notifications,
    or a filter that was renamed meanwhile)."""
    return dict(added_filters()).get(spec) or spec_label(spec)


def parse_date(text):
    """yyyy-mm-dd (what date inputs send) or dd.mm.yyyy (older links) -> datetime
    (midnight, server time), or None."""
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            pass
    return None


FILTER_KEYS = ("q", "codec", "status", "added")


def file_filters(src):
    """Filter values from a request (query string or form). codec and status are lists: codec
    names, "unknown" (not probed) and the groups in CODEC_GROUPS can be combined, and a file
    matches any of the chosen statuses. added is a spec (see parse_spec, normalized) or
    "custom" with from/to (yyyy-mm-dd, or dd.mm.yyyy from older links, either may be empty);
    they are kept as yyyy-mm-dd, invalid dates are left out (see added_problem)."""
    filters = {"q": src.get("q", "").strip()} if src.get("q", "").strip() else {}
    for key in ("codec", "status"):
        values = list(dict.fromkeys(v.strip() for v in src.getlist(key) if v.strip()))
        if values:
            filters[key] = values
    added = src.get("added", "").strip()
    if added == "custom":
        dates = {k: parse_date(src.get(k, "")).strftime("%Y-%m-%d") for k in ("from", "to") if parse_date(src.get(k, ""))}
        if dates:
            filters.update(added="custom", **dates)
    elif parse_spec(added):
        filters["added"] = make_spec(*parse_spec(added))
    return filters


def same_filters(a, b):
    """True if two filter dicts select the same files (the order of codecs and statuses doesn't matter)."""
    norm = lambda f: {k: sorted(v) if isinstance(v, list) else v for k, v in f.items()}
    return norm(a) == norm(b)


def default_filters():
    """The Files page's default filters (FILES_DEFAULT_FILTERS in config.env, a query string
    such as "codec=group:other&added=24h"); {} = all files."""
    return file_filters(MultiDict(urllib.parse.parse_qsl(enc.CONFIG.get("FILES_DEFAULT_FILTERS") or "")))


def page_filters(src):
    """Filters of a Files page request: those in the URL, or the defaults if it sets none.
    f=1 marks filters chosen on the page, so "all files" isn't replaced by the defaults."""
    if "f" in src or any(k in src for k in FILTER_KEYS):
        return file_filters(src)
    return default_filters()


def added_problem(src):
    """Message for an invalid custom date range, or None."""
    if src.get("added") != "custom":
        return None
    bad = [src.get(k, "").strip() for k in ("from", "to") if src.get(k, "").strip() and not parse_date(src.get(k, ""))]
    if bad:
        return f"Not a date: {', '.join(bad)}. Pick the dates with the date fields."
    if not any(src.get(k, "").strip() for k in ("from", "to")):
        return "Pick a start or end date for the custom range."
    lo, hi = parse_date(src.get("from", "")), parse_date(src.get("to", ""))
    if lo and hi and lo > hi:
        return "The start date is after the end date."
    return None


def added_bounds(filters):
    """(from, to) as epoch seconds for the date added filter (either may be None), or None."""
    added = filters.get("added")
    if added == "custom":
        lo, hi = parse_date(filters.get("from", "")), parse_date(filters.get("to", ""))
        return (lo.timestamp() if lo else None,
                (hi + timedelta(days=1)).timestamp() if hi else None)   # "to" includes that whole day
    parsed = parse_spec(added) if added else None
    if parsed:
        newer, older = parsed
        return (ago(*newer).timestamp() if newer else None, ago(*older).timestamp() if older else None)
    return None


def filter_sql(filters, path=""):
    """WHERE clause and parameters for the filters, limited to the folder `path`."""
    where, params = [], []
    bounds = added_bounds(filters)
    if bounds:
        for op, value in zip((">=", "<"), bounds):
            if value is not None:
                where.append(f"added {op} ?")
                params.append(value)
    if filters.get("q"):
        where.append("instr(pylower(key), ?) > 0")
        params.append(filters["q"].lower())
    if filters.get("codec"):                    # any of the selected codecs or groups
        good = sorted(enc.OPTIMIZED_CODECS)
        names = [c for c in filters["codec"] if c != UNKNOWN_CODEC and c not in CODEC_GROUPS]
        alts = []
        if names:
            alts.append(f"video_codec IN ({', '.join('?' * len(names))})")
            params += names
        if UNKNOWN_CODEC in filters["codec"]:
            alts.append("video_codec IS NULL")
        if "group:good" in filters["codec"]:
            alts.append(f"video_codec IN ({', '.join('?' * len(good))})")
            params += good
        if "group:other" in filters["codec"]:
            alts.append(f"(video_codec IS NOT NULL AND video_codec NOT IN ({', '.join('?' * len(good))}))")
            params += good
        where.append("(" + " OR ".join(alts) + ")")
    if filters.get("status"):
        where.append(f"status IN ({', '.join('?' * len(filters['status']))})")
        params += filters["status"]
    if path:                                    # all keys below path/ ("0" sorts right after "/")
        where.append("key >= ? AND key < ?")
        params += [path + "/", path + "0"]
    return (" WHERE " + " AND ".join(where)) if where else "", params


def db():
    con = enc.connect()
    con.create_function("pylower", 1, str.lower, deterministic=True)   # Unicode-aware, unlike lower()
    con.create_function("parent", 1, parent, deterministic=True)
    return con


def parent(key):
    """The folder of a key ("share1/A/b.mkv" -> "share1/A"), "" for a share."""
    return key[:max(key.rfind("/"), 0)]


def root_folders():
    """Key prefix -> (share name, folder name on disk), e.g. "share4" -> ("Anime", "anime-movies")."""
    out = {}
    for prefix, cands in enc.ROOT_CANDIDATES.items():
        root = enc.first_existing(cands)
        out[prefix] = (enc.SHARE_NAMES.get(prefix, prefix), (root or Path(cands[0])).name if cands else "")
    return out


# Sortable fields of the file list: field -> (label, sort key of a row). Rows without a
# value (e.g. not probed) always come last, in both directions.
SORT_FIELDS = {
    "name":       ("File", lambda r: natural(r["key"].rsplit("/", 1)[-1])),
    "codec":      ("Codec", lambda r: codec_name(r["video_codec"]).lower() if r["video_codec"] else None),
    "resolution": ("Resolution", lambda r: r["width"] * r["height"] if r["width"] and r["height"] else None),
    "bitrate":    ("Bitrate", lambda r: r["bitrate"]),
    "duration":   ("Duration", lambda r: r["duration"]),
    "size":       ("Size", lambda r: r["size"]),
    "added":      ("Added", lambda r: r["added"]),
    "status":     ("Status", lambda r: list(enc.STATUS_LABELS).index(r["status"])
                   if r["status"] in enc.STATUS_LABELS else len(enc.STATUS_LABELS)),
}
# How folders are ordered for a field: by size, by optimized share, by their newest file,
# otherwise by name
FOLDER_SORT = {"size": lambda f: f["size"], "status": lambda f: f["share"], "added": lambda f: f["added"]}


def sort_args(src, fields=None):
    """{"sort": field, "dir": "asc"|"desc"} from a request, or {} for no sorting (the
    default order)."""
    fields = fields or SORT_FIELDS
    if src.get("sort") not in fields:
        return {}
    return {"sort": src["sort"], "dir": "desc" if src.get("dir") == "desc" else "asc"}


def next_sort(field, sort):
    """Clicking a column header cycles: ascending -> descending -> no sorting."""
    if sort.get("sort") != field:
        return {"sort": field, "dir": "asc"}
    return {"sort": field, "dir": "desc"} if sort["dir"] == "asc" else {"sort": "none"}


def sort_arrow(field, sort):
    return ("▲" if sort["dir"] == "asc" else "▼") if sort.get("sort") == field else ""


def sort_rows(rows, keyfunc, descending, tiebreak=None):
    """Sort with rows lacking a value last in both directions; equal values keep the
    order of tiebreak (e.g. by name), since Python's sort is stable."""
    if tiebreak:
        rows = sorted(rows, key=tiebreak)
    have = [r for r in rows if keyfunc(r) is not None]
    missing = [r for r in rows if keyfunc(r) is None]
    return sorted(have, key=keyfunc, reverse=descending) + missing


def tree_level(path, filters, queued, offset=0, sort=None):
    """Direct subfolders and files of `path` ("" = top level) that match the filters.
    Each folder counts its files: optimized (status h265: optimized codec or name),
    unknown (not probed) and other, and offered, queued, awaiting review and failed (offered
    files whose last encode failed). Returns (folders, files of the requested page, number of
    files in total)."""
    clause, params = filter_sql(filters, path)
    plen = len(path) + 1 if path else 0
    sort = sort or {"sort": "name", "dir": "asc"}          # no sorting = by name
    where = clause + (" AND " if clause else " WHERE ")
    start = plen + 1                            # first character after "path/"
    folders = {}
    with closing(db()) as con:
        # Subfolders: SQLite groups by the next path part and counts (fast for 70,000+ files)
        q_sum = f_sum = "0"
        if queued:
            con.execute("CREATE TEMP TABLE q (key TEXT PRIMARY KEY)")
            con.executemany("INSERT OR IGNORE INTO q VALUES (?)", [(k,) for k in queued])
            q_sum = "SUM(key IN (SELECT key FROM q))"
        failed = [k for k, (st, _) in enc.load_results().items() if st == "FAIL"]
        if failed:
            con.execute("CREATE TEMP TABLE failed (key TEXT PRIMARY KEY)")
            con.executemany("INSERT OR IGNORE INTO failed VALUES (?)", [(k,) for k in failed])
            f_sum = "SUM(status IS 'offer' AND key IN (SELECT key FROM failed))"
        for head, count, size, optimized, unknown, in_queue, added, offered, waiting, n_failed in con.execute(
                f"SELECT substr(key, ?, instr(substr(key, ?), '/') - 1), COUNT(*), COALESCE(SUM(size), 0), "
                f"SUM(status IS 'h265'), SUM(status IS NOT 'h265' AND video_codec IS NULL), {q_sum}, MAX(added), "
                f"SUM(status IS 'offer'), SUM(status IS 'waiting'), {f_sum} "
                f"FROM files{where}instr(substr(key, ?), '/') > 0 GROUP BY 1", [start, start] + params + [start]):
            folders[head] = {"name": head, "path": f"{path}/{head}" if path else head, "count": count,
                             "size": size, "optimized": optimized, "unknown": unknown, "selectable": count - in_queue,
                             "added": added, "states": [(n, label) for n, label in (
                                 (offered, "offered"), (in_queue, "queued"), (waiting, "to review"),
                                 (n_failed, "failed")) if n]}
        # Files directly in this folder, sorted (only their rows are loaded)
        cols = ("key", "size", "status", "video_codec", "bitrate", "duration", "width", "height", "added")
        here = [dict(zip(cols, r)) for r in con.execute(
            f"SELECT {', '.join(cols)} FROM files{where}instr(substr(key, ?), '/') = 0", params + [start])]
        keys = [r["key"] for r in sort_rows(here, SORT_FIELDS[sort["sort"]][1], sort["dir"] == "desc",
                                             tiebreak=SORT_FIELDS["name"][1])]
        page = keys[offset:offset + PAGE_SIZE]
        rows = {}
        if page:
            cols = ", ".join(enc.FILE_COLUMNS)
            marks = ", ".join("?" * len(page))
            rows = {r[0]: dict(zip(enc.FILE_COLUMNS, r))
                    for r in con.execute(f"SELECT {cols} FROM files WHERE key IN ({marks})", page)}
    if not path:                                # top level: shares, shown by name
        for prefix, (name, folder) in root_folders().items():
            if prefix in folders:
                folders[prefix]["name"] = name
                if folder != name:
                    folders[prefix]["note"] = folder
    for f in folders.values():
        f["other"] = f["count"] - f["optimized"] - f["unknown"]
        f["share"] = f["optimized"] / f["count"] * 100 if f["count"] else 0
    files = [dict(rows[k], name=k[plen:]) for k in page if k in rows]
    ordered = sorted(folders.values(), key=lambda f: natural(f["name"]))
    if sort["sort"] in FOLDER_SORT:
        ordered = sort_rows(ordered, FOLDER_SORT[sort["sort"]], sort["dir"] == "desc")
    elif sort["sort"] == "name" and sort["dir"] == "desc":
        ordered.reverse()
    return ordered, files, len(keys)


def activity_version():
    """Changes when the file being encoded or the results change (folder cache version)."""
    cur = enc.current_progress()
    try:
        size = enc.RESULTS_FILE.stat().st_size
    except OSError:
        size = 0
    return (cur["key"] if cur else None, size)


def decorate_files(files):
    """Add to file rows what the database doesn't know: a finished encode, an open replace, the
    running encode and a failed last encode."""
    # Finished encodes, for the Replace button. A file whose encode is in the output folder is
    # awaiting review even if the database still says "queued": only the next scan updates
    # that status (the worker doesn't write to the database).
    if any(f["status"] in ("waiting", "queued") for f in files):
        enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
        encoded = enc.encoded_files(enc_dir)
        pending = enc.open_replaces()
        used = enc.encode_presets()
        for f in files:
            f["encoded"] = encoded.get(Path(f["name"]).stem.lower()) if f["status"] in ("waiting", "queued") else None
            if f["encoded"]:
                f["status"] = "waiting"
                try:
                    f["enc_bitrate"] = encode_bitrate((enc_dir / f["encoded"]).stat().st_size, f["duration"])
                except OSError:
                    pass
                f["preset_name"] = presets.name_of(used[f["key"]]) if used.get(f["key"]) else ""
            f["replacing"] = f["key"] in pending
            f["replace_id"] = pending[f["key"]][0] if f["replacing"] and not pending[f["key"]][1] else None
    # The file being encoded is shown as such, and a file whose last encode failed is marked
    # (a later success or a rescan to "waiting" clears it: only the latest result counts).
    cur = enc.current_progress()
    results = enc.load_results() if files else {}
    for f in files:
        f["encoding"] = bool(cur) and cur["key"] == f["key"]
        r = results.get(f["key"])
        f["failed"] = bool(r and r[0] == "FAIL" and f["status"] == "offer")


def sort_links(filters, sort, **place):
    """Column header links: field -> (URL of the Files page with the next sort state, arrow or "").
    place: folder and sub of the page, kept in the links."""
    return {field: (url_for("files", f=1, **place, **filters, **next_sort(field, sort)), sort_arrow(field, sort))
            for field in SORT_FIELDS}


def facet_counts(filters):
    """Numbers of the filter panel: files per codec, status and date added filter, each
    counted with the other filters applied, so a number says how many files that choice shows.
    The last combination is kept until the database changes (the date filters count from now,
    so at most a minute)."""
    key = (enc.files_version(), json.dumps(filters, sort_keys=True, default=str), tuple(added_filters()),
           int(time.time() // 60))
    return cached("facets", key, lambda: count_facets(filters))


def count_facets(filters):
    """One pass (one sequential read) over the files that match the search: per codec and status, whether they pass the
    chosen codecs and statuses, and how many pass each date filter."""
    def test(*keys):                            # one facet's condition as an SQL expression
        clause, params = filter_sql({k: filters[k] for k in keys if k in filters})
        return clause.removeprefix(" WHERE ") or "1", params
    specs = [spec for spec, _ in added_filters()]
    if filters.get("added") not in (None, "custom") and filters["added"] not in specs:
        specs.append(filters["added"])
    codec_ok, params = test("codec")
    status_ok, more = test("status")
    params += more
    added_ok, more = test("added", "from", "to")
    sums = [f"COALESCE(SUM({added_ok}), 0)"]
    params += more
    for spec in specs:
        cond, more = filter_sql({"added": spec})
        sums.append(f"COALESCE(SUM({cond.removeprefix(' WHERE ')}), 0)")
        params += more
    clause, more = filter_sql({"q": filters["q"]} if filters.get("q") else {})
    with closing(db()) as con:
        # The conditions on codec and status are checked once per group. NOT INDEXED: the index on them
        # would be read together with every row in a random order, which takes twice as long
        rows = con.execute(
            f"SELECT COALESCE(video_codec, '{UNKNOWN_CODEC}'), status, {codec_ok}, {status_ok}, n, "
            f"{', '.join(f'n{i}' for i in range(len(sums)))} FROM (SELECT video_codec, status, COUNT(*) AS n, "
            f"{', '.join(f'{s} AS n{i}' for i, s in enumerate(sums))} FROM files NOT INDEXED{clause} "
            "GROUP BY video_codec, status)", params + more).fetchall()
    codecs, statuses, added = Counter(), Counter(), [0] * (1 + len(specs))
    for codec, status, c_ok, s_ok, count, matching, *per_spec in rows:
        if s_ok and matching:
            codecs[codec] += matching
        if c_ok and matching:
            statuses[status] += matching
        if c_ok and s_ok:
            added = [a + b for a, b in zip(added, [count] + per_spec)]
    codecs = codecs.most_common()
    groups = {k: sum(n for c, n in codecs if codec_class(c) == k.split(":")[1]) for k in CODEC_GROUPS}
    singles = [(c, n) for c, n in codecs if c != UNKNOWN_CODEC]
    singles += [(c, 0) for c in filters.get("codec", []) if c not in CODEC_GROUPS and c != UNKNOWN_CODEC
                and c not in dict(singles)]      # chosen, but no file matches the other filters
    return {"codecs": singles, "unknown": dict(codecs).get(UNKNOWN_CODEC, 0),
            "groups": groups, "statuses": dict(statuses), "added_any": added[0], "added": dict(zip(specs, added[1:]))}


def filter_label(key, value, filters):
    """How an active filter value is shown in the chips above the list."""
    if key == "q":
        return f"“{value}”"
    if key == "codec":
        return CODEC_GROUPS.get(value) or codec_name(value)
    if key == "status":
        return enc.STATUS_LABELS.get(value, value)
    if value == "custom":
        shown = lambda d: parse_date(d).strftime(DATE_FORMATS[date_format()]) if d else ""
        lo, hi = shown(filters.get("from")), shown(filters.get("to"))
        return f"Added {lo} to {hi}" if lo and hi else f"Added since {lo}" if lo else f"Added until {hi}"
    return f"Added: {added_label(value)[0].lower()}{added_label(value)[1:]}"


def filter_chips(filters, **place):
    """[(label, URL of the page without that value)] for every active filter value. place: as in sort_links()."""
    chips = []
    for key in FILTER_KEYS:
        values = filters.get(key)
        for value in (values if isinstance(values, list) else [values] if values else []):
            rest = {k: v for k, v in filters.items() if k != key and not (key == "added" and k in ("from", "to"))}
            if isinstance(values, list) and len(values) > 1:
                rest[key] = [v for v in values if v != value]
            label = {"codec": "Codec: ", "status": "Status: "}.get(key, "") + filter_label(key, value, filters)
            chips.append((label, url_for("files", f=1, **place, **rest)))
    return chips


def library_summary():
    """Totals, codec and status counts and unscanned shares; cached until the database changes."""
    def compute():
        with closing(db()) as con:
            total, total_size, opt_size = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0), COALESCE(SUM(CASE WHEN status = 'h265' THEN size END), 0) "
                "FROM files").fetchone()
            codecs = con.execute(f"SELECT COALESCE(video_codec, '{UNKNOWN_CODEC}'), COUNT(*) FROM files "
                                 "GROUP BY 1 ORDER BY 2 DESC").fetchall()
            statuses = dict(con.execute("SELECT status, COUNT(*) FROM files GROUP BY status").fetchall())
        unscanned = [enc.SHARE_NAMES[p] for p, i in share_info().items() if not i["files"]]
        return total, total_size, opt_size, codecs, statuses, unscanned
    return cached(("summary", tuple(enc.ROOT_CANDIDATES)), enc.db_version(), compute)


def sort_state(src, name, fields=None):
    """The list's sort: from the request if it sets one (sort=none = off), otherwise the
    one remembered in the session, so it survives switching pages and reloading."""
    if "sort" in src:
        sort = sort_args(src, fields)
        session[f"sort:{name}"] = sort
        return sort
    return sort_args(session.get(f"sort:{name}", {}), fields)


def squeeze(html):
    """Collapse the template's indentation between tags (renders the same, parses faster)."""
    return re.sub(r">\s+<", "> <", html)


# ─── Files in panes: folder tree, one folder's content, selection ─────────────
# The numbers of all folders come from one pass over the files (folder_tree(): grouped by folder,
# then added up to the parents), without and, if there are filters, with them. Every answer below
# reads them: a level of the tree, a folder's header, the place of a page in a long file list.

class Recent:
    """The last few results of slow lookups in the files table, for its current version only."""

    def __init__(self, size):
        self.size, self.version, self.items, self.lock = size, None, {}, threading.RLock()
        self.used = -1e9                        # time.monotonic() of the last request (not of warm_folders())

    def refresh(self):
        version = (enc.files_version(), tuple(enc.SHARE_NAMES.items()))
        if version != self.version:
            self.version, self.items = version, {}

    def get(self, key, compute):
        with self.lock:                         # a second request for the same thing waits for the first
            self.refresh()
            if key in self.items:
                self.items[key] = self.items.pop(key)   # most recently used last
            else:
                self.items[key] = compute()
                while len(self.items) > self.size:
                    del self.items[next(iter(self.items))]
            return self.items[key]


FOLDER_TREES = Recent(8)
FOLDER_MARKS = Recent(16)
FILE_ORDERS = Recent(4)


def filter_key(filters):
    """Cache key of filters (date filters count from now, so at most a minute)."""
    return json.dumps(filters, sort_keys=True) + (str(int(time.time() // 60)) if filters.get("added") else "")


def files_in(path):
    """FROM of a query limited to a folder: by the key range. With date or status filters SQLite would
    pick their index and read far more rows than the folder has."""
    return "files INDEXED BY sqlite_autoindex_files_1" if path else "files"


def and_sql(clause, cond):
    return f"{clause} AND {cond}" if clause else f" WHERE {cond}"


def folder_tree(path="", filters=None, extra=None):
    """The folders from `path` ("" = the library) down with the files that match the filters:
    {"n": files in all, "sums": {folder: [files, bytes, optimized, not probed, offered, awaiting
    review, newest "added", files directly in it, bytes optimized]} (each with everything below; with filters or extra only the
    files, the bytes and the files directly in it), "kids": {folder:
    its subfolders by name}}. extra: another condition (SQL, parameters)."""
    filters = filters or {}
    fkey = (filter_key(filters), repr(extra))
    with FOLDER_TREES.lock:
        FOLDER_TREES.refresh()
        above = path
        while above:                            # part of a tree that is there already?
            above = parent(above)
            tree = FOLDER_TREES.items.get((above, fkey))
            if tree:
                return dict(tree, n=tree["sums"].get(path, [0])[0])
        return FOLDER_TREES.get((path, fkey), lambda: read_tree(path, filters, extra))


NO_SUMS = [0] * 9


def warm_folders():
    """Count the folders again soon after files changed (event_loop()), if the Files page was used in the
    last 10 minutes, so the next click doesn't wait for it."""
    if time.monotonic() - FOLDER_TREES.used < 600:
        folder_tree()


def read_tree(path, filters, extra):
    clause, params = filter_sql(filters, path)
    if extra:
        clause, params = and_sql(clause, extra[0]), params + list(extra[1])
    # With filters only the numbers of files and bytes are shown
    more = "0, 0, 0, 0, 0, COUNT(*), 0" if filters or extra else (
        "SUM(status IS 'h265'), SUM(status IS NOT 'h265' AND video_codec IS NULL), SUM(status IS 'offer'), "
        "SUM(status IS 'waiting'), COALESCE(MAX(added), 0), COUNT(*), COALESCE(SUM(CASE WHEN status = 'h265' THEN size END), 0)")
    with closing(db()) as con:
        rows = con.execute(f"SELECT parent(key), COUNT(*), COALESCE(SUM(size), 0), {more} "
                           f"FROM {files_in(path) if path else 'files NOT INDEXED'}{clause} GROUP BY 1", params).fetchall()
    sums = {r[0]: list(r[1:]) for r in rows}    # (IS: during a first scan files have no status yet)
    kids, todo = {}, list(sums)
    for folder in todo:                         # grows: folders that only hold folders
        if folder != path:
            above = parent(folder)
            kids.setdefault(above, []).append(folder)
            if above not in sums:
                sums[above] = NO_SUMS[:]
                todo.append(above)
    for folder in sorted((f for f in sums if f != path), key=lambda f: -f.count("/")):   # deepest first
        x, up = sums[folder], sums[parent(folder)]
        for i in range(6):
            up[i] += x[i]
        up[6] = max(up[6], x[6])
        up[8] += x[8]
    return {"n": sums.get(path, [0])[0], "sums": sums, "kids": kids, "sorted": set()}


def folder_name(path):
    return path.rsplit("/", 1)[-1] if "/" in path else enc.SHARE_NAMES.get(path, path)


def subfolders(tree, path):
    """Paths of a folder's subfolders, "Season 2" before "Season 10" (shares by their name)."""
    if path not in tree["sorted"]:              # a new list: another request may be reading the old one
        tree["kids"][path] = sorted(tree["kids"].get(path, []), key=lambda f: natural(folder_name(f)))
        tree["sorted"].add(path)
    return tree["kids"][path]


def folder_marks(filters, queued):
    """Files that match the filters and wait in the queue, or whose last encode failed, per folder
    (with everything below): ({folder: queued}, {folder: failed})."""
    def compute():
        failed = [k for k, (st, _) in enc.load_results().items() if st == "FAIL"]
        clause, params = filter_sql(filters)
        out = []
        with closing(db()) as con:
            for keys, cond in ((queued, clause), (failed, and_sql(clause, "status = 'offer'"))):
                con.execute("CREATE TEMP TABLE IF NOT EXISTS picked (key TEXT PRIMARY KEY)")
                con.execute("DELETE FROM picked")
                con.executemany("INSERT OR IGNORE INTO picked VALUES (?)", [(k,) for k in keys])
                count = Counter()
                for (key,) in con.execute(f"SELECT key FROM picked CROSS JOIN files USING (key){cond}", params):
                    while key:
                        key = parent(key)
                        count[key] += 1
                out.append(count)
        return out
    results = enc.RESULTS_FILE.stat().st_size if enc.RESULTS_FILE.exists() else 0
    return FOLDER_MARKS.get((filter_key(filters), hash(frozenset(queued)), results), compute)


def offline_prefixes():
    """Key prefixes of the shares that aren't reachable (offline_now() knows their names)."""
    offline = offline_now()
    return {p for p, name in enc.SHARE_NAMES.items() if name in offline}


def folder_crumbs(path):
    """[(name, path)] from the share down to the folder itself."""
    parts = path.split("/") if path else []
    steps = ["/".join(parts[:i + 1]) for i in range(len(parts))]
    return [(folder_name(p), p) for p in steps]


def folder_counter(path, filters, queued):
    """A function that returns the numbers of `path` or a folder below it, for a row of the tree or
    the list and for the header. count, size, optimized, other, unknown, pct and states cover all
    its files; matches and match_size those the filters show (without filters: all), selectable
    those of them that aren't queued yet."""
    FOLDER_TREES.used = time.monotonic()
    tree = folder_tree(path)
    sums, found = tree["sums"], folder_tree(path, filters)["sums"] if filters else tree["sums"]
    in_queue, failed = folder_marks({}, queued)
    shown_queue = folder_marks(filters, queued)[0] if filters else in_queue
    offline = offline_prefixes()

    def numbers(folder):
        count, size, good, unknown, offered, waiting, added, own, _ = sums.get(folder, NO_SUMS)
        shown = found.get(folder, NO_SUMS)
        return {"path": folder, "name": folder_name(folder) if folder else "Library", "count": count, "size": size,
                "optimized": good, "unknown": unknown, "other": count - good - unknown, "added": added, "own": own,
                "pct": good * 100 // count if count else None, "matches": shown[0], "match_size": shown[1],
                "own_matches": shown[7], "selectable": shown[0] - shown_queue[folder],
                "has_folders": bool(tree["kids"].get(folder)), "offline": folder.split("/", 1)[0] in offline,
                "unscanned": not count,
                "states": [(n, label) for n, label in ((offered, "offered"), (in_queue[folder], "queued"),
                                                       (waiting, "to review"), (failed[folder], "failed")) if n]}
    return numbers


FOLDER_ORDER = {"size": 1, "added": 6}          # columns that also sort folders: place in folder_tree()'s sums


def folder_level(path, filters, queued, offset=0, sort=None, count=0):
    """A page (FOLDER_PAGE, or count if more are shown already) of a folder's subfolders (folder_counter()): {"folders", "total", "matching" (how many
    have matches), "prev" and "next" (offsets of the pages around it, or None)}. Folders without
    a match are included. The shares (path "") are never paged and include those without files."""
    sort = sort or {}
    tree = folder_tree(path)
    paths = subfolders(tree, path)
    if not path:                                # also shares that weren't scanned yet
        paths = sorted(set(paths) | set(enc.ROOT_CANDIDATES), key=lambda p: natural(folder_name(p)))
    sums, field, down = tree["sums"], sort.get("sort"), sort.get("dir") == "desc"
    if field in FOLDER_ORDER:
        paths = sorted(paths, key=lambda p: sums.get(p, NO_SUMS)[FOLDER_ORDER[field]], reverse=down)
    elif field == "status":                     # by optimized share
        paths = sorted(paths, key=lambda p: sums[p][2] / sums[p][0] if p in sums else 0, reverse=down)
    elif field == "name" and down:
        paths = paths[::-1]
    found = folder_tree(path, filters)["sums"] if filters else sums
    end = offset + max(count, FOLDER_PAGE) if path else len(paths)
    numbers = folder_counter(path, filters, queued)
    return {"folders": [numbers(p) for p in paths[offset:end]], "total": len(paths),
            "matching": sum(1 for p in paths if p in found), "shown": min(end, len(paths)),
            "prev": max(offset - FOLDER_PAGE, 0) if offset else None, "next": end if end < len(paths) else None}


def open_tree(path, filters, queued, folder="", opened=None):
    """folder_level() of `path`, and of every folder from there down to `folder` and `folder` itself, so
    the tree can be shown opened at it: such a folder has its level as "open". A level with many folders starts
    at the page that holds the one to open ("prev" is set if there are folders before it).
    opened: {folder: (first, last) shown of its subfolders}, the folders open on the page. They are opened
    again, and `folder` itself only if it is one of them."""
    offset, count, step = 0, 0, ""
    if opened and path in opened:
        offset, count = opened[path][0], opened[path][1] - opened[path][0]
    if folder and (not path or folder.startswith(path + "/")):
        step = "/".join(folder.split("/")[:path.count("/") + 2 if path else 1])
        paths = subfolders(folder_tree(path), path)
        if path and step in paths and not offset <= paths.index(step) < offset + max(count, FOLDER_PAGE):
            offset, count = paths.index(step) // FOLDER_PAGE * FOLDER_PAGE, 0
    level = folder_level(path, filters, queued, offset, count=count)
    for f in level["folders"]:
        on_the_way = f["path"] == step and (opened is None or step != folder)
        if f["has_folders"] and (on_the_way or (opened and f["path"] in opened)):
            f["open"] = open_tree(f["path"], filters, queued, folder, opened)
    return dict(level, path=path, first=offset)


# How a file list is sorted (file_page()). By a number: SQLite sorts and cuts the page out.
NUMBER_ORDER = {"bitrate": "bitrate", "duration": "duration", "size": "size", "added": "added"}
# By a value many files share: field -> (SQL expression, sort key of a value); None sorts last.
VALUE_ORDER = {
    "codec": ("video_codec", lambda v: codec_name(v).lower() if v else None),
    "resolution": ("CASE WHEN width > 0 AND height > 0 THEN width * height END", lambda v: v),
    "status": ("status", lambda v: list(enc.STATUS_LABELS).index(v) if v in enc.STATUS_LABELS else len(enc.STATUS_LABELS)),
}
FIRST_DIGIT = re.compile(r"\d")


def path_order(key):
    """Sort key of a file: like the folder tree, files of a folder before its subfolders."""
    parts = key.split("/")
    return [natural(enc.SHARE_NAMES.get(parts[0], parts[0]))] + [natural(p) for p in parts[1:-1]], natural(parts[-1])


def file_page(path, filters, sort, offset, sub, need=PAGE_SIZE):
    """Keys of one page (need) of the files that match the filters: those directly in `path`, or with sub
    all below it. Without a sort in the order of the tree, by name by file name. Equal values follow the
    order of the tree (numbers: of the key). No list is sorted or loaded as a whole."""
    clause, params = filter_sql(filters, path)
    if not sub:
        clause, params = and_sql(clause, "instr(substr(key, ?), '/') = 0"), params + [len(path) + 2 if path else 1]
    field, down = sort.get("sort"), sort.get("dir") == "desc"
    if field in NUMBER_ORDER:
        col = NUMBER_ORDER[field]
        with closing(db()) as con:
            return [k for (k,) in con.execute(f"SELECT key FROM {files_in(path)}{clause} ORDER BY {col} IS NULL, {col} "
                                              f"{'DESC' if down else 'ASC'}, key LIMIT ? OFFSET ?", params + [need, offset])]
    if field == "name" or (not field and not sub):
        return name_page(path, filters, sub, clause, params, down, offset, need)
    if field not in VALUE_ORDER:
        return walk_page(path, filters, None, sub, offset, need)
    expr, order = VALUE_ORDER[field]
    def values():                               # [(sort key, [raw values], files)], in the list's order
        with closing(db()) as con:
            rows = con.execute(f"SELECT {expr}, COUNT(*) FROM {files_in(path)}{clause} GROUP BY 1", params).fetchall()
        groups = {}
        for value, n in rows:
            group = groups.setdefault(order(value), [[], 0])
            group[0].append(value)
            group[1] += n
        have = sorted((k for k in groups if k is not None), reverse=down)
        return [groups[k] for k in have + ([None] if None in groups else [])]
    out = []
    for raw, n in FILE_ORDERS.get((path, filter_key(filters), sub, field, down), values):
        if offset >= n:
            offset -= n
            continue
        real = [v for v in raw if v is not None]
        extra = (f"{expr} IN ({', '.join('?' * len(real))})", real) if real else (f"{expr} IS NULL", [])
        out += walk_page(path, filters, extra, sub, offset, need - len(out))
        offset = 0
        if len(out) >= need:
            break
    return out


def walk_page(path, filters, extra, sub, offset, need):
    """Files offset … offset + need of a folder in the order of the tree. The folders' counts say
    which ones hold them, so only those are read."""
    tree = folder_tree(path, filters, extra)
    out = []
    with closing(db()) as con:
        def visit(folder, skip):
            own = tree["sums"][folder][7]
            if skip < own:
                clause, params = filter_sql(filters, folder)
                clause, params = and_sql(clause, "instr(substr(key, ?), '/') = 0"), params + [len(folder) + 2 if folder else 1]
                if extra:
                    clause, params = and_sql(clause, extra[0]), params + list(extra[1])
                keys = sorted((k for (k,) in con.execute(f"SELECT key FROM {files_in(folder)}{clause}", params)),
                              key=lambda k: natural(k.rsplit("/", 1)[-1]))
                out.extend(keys[skip:skip + need - len(out)])
            skip = max(skip - own, 0)
            for kid in subfolders(tree, folder) if sub else ():
                if len(out) >= need:
                    return
                n = tree["sums"][kid][0]
                if skip < n:
                    visit(kid, skip)
                skip = max(skip - n, 0)
        if path in tree["sums"]:
            visit(path, offset)
    return out


def name_page(path, filters, sub, clause, params, down, offset, need):
    """Files offset … offset + need by file name. natural() starts with the text before the first
    digit, so the files are put into one group per such text and only the groups on the page are sorted."""
    def groups():
        found = {}
        with closing(db()) as con:
            for (key,) in con.execute(f"SELECT key FROM {files_in(path)}{clause}", params):
                start = key.rfind("/") + 1
                digit = FIRST_DIGIT.search(key, start)
                found.setdefault(key[start:digit.start() if digit else None].lower(), []).append(key)
        return [found[k] for k in sorted(found, reverse=down)]
    out = []
    for group in FILE_ORDERS.get((path, filter_key(filters), sub, "name", down), groups):
        if offset < len(group):
            keys = sorted(sorted(group, key=path_order), key=lambda k: natural(k.rsplit("/", 1)[-1]), reverse=down)
            out += keys[offset:offset + need - len(out)]
            if len(out) >= need:
                break
        offset = max(offset - len(group), 0)
    return out


def file_rows(keys, path, sub):
    """Rows of _file_rows.html for these keys; with sub each has the folders between `path` and
    the file as "where"."""
    cols = ", ".join(enc.FILE_COLUMNS)
    rows = {}
    with closing(db()) as con:
        for i in range(0, len(keys), 900):
            part = keys[i:i + 900]
            rows.update((r[0], dict(zip(enc.FILE_COLUMNS, r))) for r in con.execute(
                f"SELECT {cols} FROM files WHERE key IN ({', '.join('?' * len(part))})", part))
    out = []
    for key in keys:
        if key in rows:                         # (a scan may have removed it just now)
            steps = folder_crumbs(parent(key))[path.count("/") + 1 if path else 0:]
            out.append(dict(rows[key], name=key.rsplit("/", 1)[-1], folder=parent(key),
                            where=" › ".join(name for name, _ in steps) if sub else ""))
    decorate_files(out)
    return out


def include_subfolders(src, filters):
    """sub=1 / sub=0 from the request; without it subfolders are included while filters or a
    search are active (their matches are usually further down)."""
    return src["sub"] == "1" if src.get("sub") in ("0", "1") else bool(filters)


def folder_content(path, filters, sort, queued, sub, offset=0, dir_offset=0, rows=PAGE_SIZE, dirs=0):
    """What the page shows for one folder: its numbers ("folder"), a page of its subfolders
    ("level", not with sub) and a page of files (rows and dirs: more than one page, if shown already)."""
    folder = folder_counter(path, filters, queued)(path)
    total = folder["matches"] if sub else folder["own_matches"]
    level = folder_level(path, filters, queued, dir_offset, sort, dirs)
    files = file_rows(file_page(path, filters, sort, offset, sub, rows), path, sub) if offset < total else []
    links = link_args(filters, sort)
    place = {k: v for k, v in (("folder", path), ("sub", links.get("sub"))) if v}
    query = dict(links, **place)
    nxt = offset + rows
    return {"folder": folder, "crumbs": folder_crumbs(path), "level": level, "sub": sub, "files": files,
            "total_files": total, "shown_files": min(nxt, total), "filters": filters, "sort": sort, "queued": queued,
            "more_url": url_for("files_content", offset=nxt, rows=1, **query) if nxt < total else None,
            "more_dirs_url": url_for("files_content", dirs=level["next"], **query) if level["next"] else None,
            "sub_url": url_for("files", **dict(query, sub=1)), "clear_url": url_for("files", f=1, **place),
            "library_url": url_for("files", **{**links, "sub": 1}), "library_matches": folder_tree("", filters)["n"], "status_labels": enc.STATUS_LABELS,
            "sort_links": sort_links(filters, sort, **place), "link_args": links}


def link_args(filters, sort):
    """Query of links to other folders: the filters, the sort and an explicit sub of this request."""
    return dict({"sub": request.args["sub"]} if request.args.get("sub") in ("0", "1") else {}, f=1, **filters, **sort)


def folder_arg(name):
    return request.args.get(name, "").strip("/")


def number_arg(name):
    value = request.args.get(name, "")
    return min(int(value), 10 ** 9) if value.isdecimal() and len(value) < 12 else 0


def folder_missing(path):
    """What to say about a folder without files: {"message", "parent" (nearest folder that exists, "" = library)}."""
    if path in enc.ROOT_CANDIDATES:
        return {"message": f"{folder_name(path)} hasn't been scanned yet, so its files aren't known.", "parent": ""}
    above = parent(path)
    while above and not folder_tree(above)["n"]:
        above = parent(above)
    return {"message": f"The folder “{path.rsplit('/', 1)[-1]}” isn't in the list. It was renamed or removed, "
                       "or it has no video files.", "parent": above}


def pane_answer(template, status=200, **ctx):
    resp = app.make_response((squeeze(render_template(template, **ctx)), status))
    resp.headers["X-Version"] = folder_version()
    return resp


@app.route("/files/tree")
def files_tree():
    """Folder pane (HTML, _folder_tree.html): the subfolders of `path` ("" = the shares), opened down
    to `folder` if given; from `offset` on for "Show more folders"."""
    if g.config_error:
        abort(409, g.config_error)
    path, filters, queued, offset = folder_arg("path"), file_filters(request.args), enc.pending_keys(), number_arg("offset")
    if path and not folder_tree(path)["n"]:
        return pane_answer("_folder_missing.html", 404, missing=folder_missing(path), link_args=link_args(filters, {}))
    level = (dict(folder_level(path, filters, queued, offset), path=path, first=offset) if "offset" in request.args
             else open_tree(path, filters, queued, folder_arg("folder")))
    return pane_answer("_folder_tree.html", level=level, filters=filters, current=folder_arg("folder"),
                       link_args=link_args(filters, sort_args(request.args)))


@app.route("/files/content")
def files_content():
    """Right side (HTML, _files_content.html) for `folder`: header, subfolders and files; with
    sub=1 all files below it. rows=1: only the file rows from `offset` on (next URL in X-Next);
    dirs=N: only the subfolder rows from N on."""
    if g.config_error:
        abort(409, g.config_error)
    path, filters = folder_arg("folder"), file_filters(request.args)
    if path and not folder_tree(path)["n"]:
        return pane_answer("_folder_missing.html", 404, missing=folder_missing(path), link_args=link_args(filters, {}))
    ctx = folder_content(path, filters, sort_args(request.args), enc.pending_keys(), include_subfolders(request.args, filters),
                         number_arg("offset"), number_arg("dirs"))
    if request.args.get("rows"):
        resp = pane_answer("_file_rows.html", **ctx)
        resp.headers["X-Next"] = ctx["more_url"] or ""
        return resp
    return pane_answer("_folder_rows.html" if ctx["level"]["prev"] is not None else "_files_content.html", **ctx)


def disk_name(names):
    """A short name for a disk of disk_view(): "Library" if it holds all shares that were read, "Output"
    for the output folder, "Movies +2" for some of the shares."""
    shares = [n for n in names if n != "Output folder"]
    if not shares:
        return "Output"
    everywhere = {n for d in disk_view()["disks"] for n in d["names"]} - {"Output folder"}
    if len(shares) > 1 and set(shares) == everywhere:
        return "Library"
    return shares[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")


def library_numbers():
    """The line above the list: videos, size, optimized (by size, in %), last scan, shares without a
    scan and the free space per disk (disk_view()). The same numbers as library_summary()."""
    sums = folder_tree()["sums"]
    total, size, optimized = (sums.get("", NO_SUMS)[i] for i in (0, 1, 8))
    disk = disk_view()
    return {"videos": total, "size": size, "optimized_pct": optimized / size * 100 if size else 0,
            "last_scan": enc.last_scan(), "unscanned": [name for p, name in enc.SHARE_NAMES.items() if p not in sums],
            "disks": [dict(d, short=disk_name(d["names"])) for d in disk["disks"]] if disk else [],
            "disk_at": disk["at"] if disk else None}


def matches_alone(filters):
    """Why nothing matches: how many files each kind of filter finds without the others, [(label, files)]."""
    kinds = [{k: filters[k] for k in keys if k in filters} for keys in (("q",), ("codec",), ("status",), ("added", "from", "to"))]
    return [(" or ".join(label for label, _ in filter_chips(kind)), folder_tree("", kind)["n"]) for kind in kinds if kind]


def open_folders(text):
    """The folders open on the page, {path: (first, last subfolder shown)}, from the JSON the page sends
    ({path: [first, last]}); None if it sends none."""
    try:
        given = json.loads(text or "null")
        return None if given is None else {str(p): (max(int(a), 0), min(int(b), int(a) + 2000)) for p, (a, b) in given.items()}
    except (ValueError, TypeError, AttributeError):
        return None


SHOWN_MAX = 2000                                # file rows that are loaded again at once when a list is refreshed


def files_page(tree=True):
    """Everything the Files page shows for its address (request.args), for the first page and for
    /files/view. With a POST the page says what it has open: `open` (open_folders()), `rows` and
    `dirs` (how many files and subfolders are listed)."""
    filters, sort = page_filters(request.args), sort_state(request.args, "files")
    path, missing, queued = folder_arg("folder"), None, enc.pending_keys()
    pool = ThreadPoolExecutor(1)                # next to the folders: SQLite reads in parallel
    facets = pool.submit(facet_counts, filters)
    pool.shutdown(wait=False)
    everything = folder_tree()
    if path and path not in everything["sums"]:
        missing = folder_missing(path)
        path = missing["parent"]
    count = lambda name, least: min(max(request.form.get(name, 0, type=int) or 0, least), SHOWN_MAX)
    content = folder_content(path, filters, sort, queued, include_subfolders(request.args, filters),
                             rows=count("rows", PAGE_SIZE), dirs=count("dirs", 0))
    links, folder, level = content["link_args"], content["folder"], content["level"]
    place = {k: v for k, v in (("folder", path), ("sub", links.get("sub"))) if v}
    ranges, defaults, found = added_filters(), default_filters(), folder_tree("", filters)["n"]
    if filters.get("added") not in (None, "custom") and filters["added"] not in dict(ranges):
        ranges.append((filters["added"], added_label(filters["added"])))   # e.g. from a notification's link
    content["alone"] = matches_alone(filters) if filters and not found else []
    chips = filter_chips(filters, **place)
    return dict(
        content, place=place, missing=missing, numbers=library_numbers(), current=path,
        tree=open_tree("", filters, queued, path, open_folders(request.form.get("open"))) if tree else None,
        facets=facets.result(), q=filters.get("q", ""), codec=filters.get("codec", []), status=filters.get("status", []),
        added=filters.get("added", "custom" if request.args.get("added") == "custom" else ""),
        date_from=filters.get("from", ""), date_to=filters.get("to", ""), added_ranges=ranges,
        added_error=added_problem(request.args), chips=chips,
        has_defaults=bool(defaults), at_defaults=same_filters(filters, defaults),
        library_files=everything["n"], sort_fields=[(f, label) for f, (label, _) in SORT_FIELDS.items()],
        state={"folder": path, "name": folder["name"], "missing": missing, "sub": content["sub"], "version": folder_version(queued),
               "files": folder["count"], "matches": folder["matches"], "library_files": everything["n"], "library_matches": found,
               "listed": content["total_files"], "folders": level["total"], "folders_matching": level["matching"],
               "filters": filters, "filter_count": len(chips) - ("q" in filters), "crumbs": content["crumbs"],
               "links": urllib.parse.urlencode(links, doseq=True)})


@app.route("/files")
def files():
    """The Files page: the folder of the address (static/files.js then changes it in place)."""
    if g.config_error or not folder_tree()["n"]:
        return render_template("files.html", empty=True)
    return render_template("files.html", ffprobe=bool(enc.FFPROBE), preset_list=preset_choices(), **files_page())


FILES_PARTS = ("numbers", "chips", "sort", "filters", "content")    # templates _files_<part>.html


@app.route("/files/view", methods=["GET", "POST"])
def files_view():
    """Everything the Files page shows for its address (same parameters as /files), as JSON with the
    HTML of its parts, for changes in place. tree=0 leaves the folder pane out (it stays as it is)."""
    if g.config_error:
        abort(409, g.config_error)
    page = files_page(request.form.get("tree") != "0")
    return dict(page["state"], html=dict(
        {part: squeeze(render_template(f"_files_{part}.html", **page)) for part in FILES_PARTS},
        **({"tree": squeeze(render_template("_folder_tree.html", **dict(page, level=page["tree"])))} if page["tree"] else {})))


def awaiting_keys(con):
    """Files whose finished encode is in the output folder: the worker leaves them out ("exists")."""
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    return [k for (k,) in con.execute("SELECT key FROM files WHERE status IN ('waiting', 'queued')")
            if Path(k).stem.lower() in encoded] if encoded else []


@app.route("/files/selection", methods=["POST"])
def files_selection():
    """What a selection holds (JSON), from the same fields as POST /queue: ticked files (`key`), ticked
    folders (`folder`) and the filters. A ticked folder stands for every file below it that
    matches the filters, a ticked file for itself, whatever the filters say. Every file counts
    once: in the topmost ticked folder that holds it, otherwise in the entry of the folder it is in.
    skip_optimized=1 (as for POST /queue): optimized files of ticked folders count as "skipped", and an
    optimized file that is ticked itself has its own entry, because it is queued. "covered": the ticked
    files that a ticked folder stands for anyway."""
    if g.config_error:
        abort(409, g.config_error)
    filters = file_filters(request.form)
    keys = list(dict.fromkeys(request.form.getlist("key")))
    folders = sorted({f.strip("/") for f in request.form.getlist("folder")} - {""}, key=path_order)
    skip = request.form.get("skip_optimized") == "1"
    ticked = set(folders)

    def top(path):                              # the topmost ticked folder at or above a path
        found = None
        while path:
            found = path if path in ticked else found
            path = parent(path)
        return found
    new = lambda kind, path, **more: dict({"kind": kind, "path": path, "name": folder_name(path),
        "where": " › ".join(n for n, _ in folder_crumbs(path)[:-1]), "files": 0, "size": 0, "queued": 0,
        "encoded": 0, "optimized": 0, "skipped": 0}, **more)
    entries, matching = {}, {}
    pending = enc.pending_keys()
    clause, params = filter_sql(filters)
    with closing(db()) as con:
        for path in folders:
            inside = top(path)
            entry = entries[path] = new("folder", path, inside=inside if inside != path else None)
            entry["missing"] = not folder_tree(path)["n"]
            if inside == path:
                where, values = filter_sql(filters, path)
                entry["files"], entry["size"], entry["optimized"] = con.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size), 0), COALESCE(SUM(status = 'h265'), 0) "
                    f"FROM {files_in(path)}{where}", values).fetchone()
                entry["skipped"] = entry["optimized"] if skip else 0
        # Ticked files, and the ones in the queue or already encoded, looked up by key
        encoded = [k for k in awaiting_keys(con) if k not in pending]
        con.execute("CREATE TEMP TABLE picked (key TEXT PRIMARY KEY)")
        con.executemany("INSERT OR IGNORE INTO picked VALUES (?)", ((k,) for k in {*keys, *pending, *encoded}))
        rows = {r[0]: r[1:] for r in con.execute("SELECT key, size, status FROM picked CROSS JOIN files USING (key)")}
        matching = {k for (k,) in con.execute(f"SELECT key FROM picked CROSS JOIN files USING (key){clause}", params)}
    single, covered = {}, []                    # ticked files that no ticked folder holds -> their entry
    for key in keys:
        holder = entries.get(top(parent(key))) if key in matching else None
        if key in rows and holder and skip and rows[key][1] == "h265":
            for field, n in (("files", 1), ("size", rows[key][0] or 0), ("optimized", 1), ("skipped", 1)):
                holder[field] -= n              # the folder's would be left out
            holder = None
        if holder:
            covered.append(key)
        elif key in rows:
            entry = entries.setdefault(("files", parent(key)), new("files", parent(key), hidden=0))
            single[key] = entry
            entry["files"] += 1
            entry["size"] += rows[key][0] or 0
            entry["optimized"] += rows[key][1] == "h265"
            entry["hidden"] += key not in matching
    for field, found in (("queued", pending), ("encoded", encoded)):
        for key in found:
            entry = single.get(key) or (entries.get(top(parent(key))) if key in matching else None)
            if entry and key in rows:
                entry[field] += 1
                if entry["skipped"] and rows[key][1] == "h265":     # in the queue already, not left out
                    entry["skipped"] -= 1
    # Selected files per folder, for the numbers in the tree; none for folders inside a ticked one
    below = Counter()
    for entry in entries.values():
        path = entry["path"]
        while path and entry["files"]:
            if top(path) in (None, path):
                below[path] += entry["files"]
            path = parent(path)
    out = sorted(entries.values(), key=lambda e: (path_order(e["path"] + "/"), e["kind"] == "files"))
    total = {k: sum(e[k] for e in out) for k in ("files", "size", "queued", "encoded", "optimized", "skipped")}
    unknown = [k for k in keys if k not in rows]
    return dict(total, to_queue=total["files"] - total["queued"] - total["skipped"], unknown=len(unknown), unknown_keys=unknown,
                covered=covered, entries=out, below=below)


def safe_next(default):
    nxt = request.form.get("next", "")             # only paths on this site, no external addresses
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else default)


def answer(msg, kind, default):
    """The answer to a button of the Status page: with json=1 {"ok", "kind", "message"} for its
    script, otherwise the message on the page shown again (next, or default)."""
    if request.form.get("json"):
        return {"ok": kind != "error", "kind": kind, "message": msg}, 409 if kind == "error" else 200
    flash(msg, kind)
    return safe_next(default)


def select_files(keys, folders, filters, statuses=None):
    """The files of a selection (web UI and API): keys as given (known ones only) plus every file
    of the folders that matches the filters (and, if given, one of the statuses), in the order of
    the Files page. Returns (keys, unknown keys, folders that are unknown or have no match)."""
    out, unknown, bad = [], [], []
    with closing(db()) as con:
        if keys:
            known = set()
            for i in range(0, len(keys), 900):
                part = keys[i:i + 900]
                known |= {k for (k,) in con.execute(f"SELECT key FROM files WHERE key IN ({', '.join('?' * len(part))})", part)}
            unknown = [k for k in keys if k not in known]
            out = [k for k in keys if k in known]
        for folder in folders:
            clause, params = filter_sql(filters, folder)
            if statuses:
                clause += (" AND " if clause else " WHERE ") + f"status IN ({', '.join('?' * len(statuses))})"
                params = params + list(statuses)
            found = [k for (k,) in con.execute(f"SELECT key FROM {files_in(folder)}{clause}", params)] if folder else []
            if not found:
                bad.append(folder)
            out += sorted(found, key=natural)
    return list(dict.fromkeys(out)), unknown, bad


def folder_version(queued=None):
    """Version of the Files page's folder contents: they only change with the database or the
    queue, so the browser keeps loaded folders for it (files.js)."""
    queued = enc.pending_keys() if queued is None else queued
    return hashlib.sha1(repr((STARTED, enc.db_version(), sorted(queued), activity_version())).encode()).hexdigest()[:12]


@app.route("/queue", methods=["POST"])
def queue():
    """Queue the selected files, plus every file (matching the active filters) in the
    selected folders. With json=1 (the Files page, which then reloads its folders in place
    and keeps them open) the answer is JSON with the message and the new folder version.
    skip_optimized=1 (also the Files page): files that are optimized already are left out, unless
    they are ticked themselves."""
    as_json = bool(request.form.get("json"))

    def back(msg, kind, status=200):
        if as_json:
            return {"ok": kind != "error", "message": msg, "kind": kind, "version": folder_version()}, status
        if status != 200:
            abort(status, msg)
        flash(msg, kind)
        return safe_next(url_for("files"))
    ticked = request.form.getlist("key")
    keys, unknown, bad_folders = select_files(ticked,
                                              [f.strip("/") for f in request.form.getlist("folder")],
                                              file_filters(request.form))
    # A ticked folder may have no match any more after the filters changed: nothing of it is queued
    bad_folders = [f for f in bad_folders if not f or not folder_tree(f)["n"]]
    if unknown:                                 # only files from the last scan can be queued
        return back("Unknown file selected. Scan again and retry.", "error", 400)
    if bad_folders:
        return back("Unknown folder selected. Scan again and retry.", "error", 400)
    preset = request.form.get("preset", "").strip() or None
    if preset and not presets.exists(preset):
        return back("Unknown preset.", "error", 400)
    if not keys:
        return back("No files selected.", "error")
    optimized = set()
    if request.form.get("skip_optimized") == "1":
        with closing(db()) as con:
            optimized = {k for (k,) in con.execute("SELECT key FROM files WHERE status = 'h265'")}.intersection(keys) - set(ticked)
        keys = [k for k in keys if k not in optimized]
        if not keys:
            return back(f"Nothing queued: {'the file is' if len(optimized) == 1 else f'all {len(optimized):,} files are'} already optimized.", "error")
    chosen = enc.write_batch(keys, preset)
    skipped = len(set(keys)) - len(chosen)
    msg = f"{len(chosen):,} file(s) queued {preset_phrase(chosen, preset)}."
    if skipped:
        msg += f" {skipped:,} already in the queue."
    if optimized:
        msg += f" {len(optimized):,} already optimized, left out."
    return back(msg, "ok" if chosen else "error")


QUEUE_PAGE = 100                                # queue entries per page on the Status page
QUEUE_RELOAD_MAX = 2000                         # rows a live update brings at most (when several pages are open)


def replace_info(rows):
    """Add "encoded" (finished encode still in the output folder: Replace… possible) and
    "replaced" (already replaced by a replace job) to rows of successfully encoded files."""
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    replaced = enc.replaced_keys()
    pending = enc.open_replaces()
    for r in rows:
        r["replacing"] = r["key"] in pending
        job_id, started = pending.get(r["key"], (None, True))
        r["replace_id"] = None if started else job_id       # not taken by the worker yet: can be cancelled
        if r.get("state", r.get("status")) == "OK":
            r["encoded"] = encoded.get(Path(r["key"]).stem.lower())
            r["replaced"] = not r["encoded"] and r["key"] in replaced
            r["original"] = r["key"].rsplit("/", 1)[-1]
    return rows


TAB_ICONS = {"Summary": "summary", "Dimensions": "crop", "Filters": "sliders", "Video": "film",
             "Audio": "speaker", "Subtitles": "captions", "More": "dots"}      # preset editor tabs (_icons.html)
VIEWS = {"queue": "Queue", "review": "Awaiting review", "history": "History", "originals": "Kept originals"}   # tabs of the Status page

# Sortable columns per tab: field -> (label, sort key of a row). No sorting = the tab's own order:
# processing order (queue), by file (awaiting review), newest first (history).
_CODEC_SORT = ("Codec", lambda i: codec_name(i["video_codec"]).lower() if i["video_codec"] else "~")
_RES_SORT = ("Resolution", lambda i: (i["width"] or 0) * (i["height"] or 0))
VIEW_SORT = {
    "queue": {
        "file":   ("File", lambda i: natural(enc.short(i["key"]))),
        "preset": ("Preset", lambda i: (presets.name_of(i["preset"]) if i["preset"] else share_preset(i["key"])["name"]).lower()),
        "codec":  _CODEC_SORT,
        "resolution": _RES_SORT,
        "bitrate": ("Bitrate", lambda i: i["bitrate"] or -1),
        "size":   ("Size", lambda i: i["size"] or -1),
        "state":  ("State", lambda i: list(enc.QUEUE_STATES).index(i["state"]) if i["state"] in enc.QUEUE_STATES else 99),
    },
    "review": {
        "file": ("File", lambda i: natural(enc.short(i["key"]))),
        "preset": ("Preset", lambda i: (presets.name_of(i["preset"]) if i["preset"] else "").lower()),
        "codec":  _CODEC_SORT,
        "resolution": _RES_SORT,
        "bitrate": ("Bitrate", lambda i: i["bitrate"] or -1),
        "size":  ("Size", lambda i: i["size"]),
        "saved": ("Saved", lambda i: i["original_size"] - i["size"] if i["original_size"] else float("-inf")),
        "at":    ("Encoded", lambda i: i["at"]),
    },
    "originals": {
        "file": ("File", lambda i: natural(i["key"])),
        "size": ("Size", lambda i: i["size"]),
        "kept": ("Kept since", lambda i: i["kept"]),
        "preset": ("Preset", lambda i: (presets.name_of(i["preset"]) if i["preset"] else "").lower()),
        "bitrate": ("Bitrate", lambda i: i["bitrate"] or -1),
    },
    "history": {
        "file":   ("File", lambda i: natural(enc.short(i["key"]))),
        "status": ("Result", lambda i: i["status"]),
        "codec":  _CODEC_SORT,
        "resolution": _RES_SORT,
        "bitrate": ("Bitrate", lambda i: i["bitrate"] or -1),
        "at":     ("Finished", lambda i: i["at"]),
    },
}
HIDDEN_DEFAULT = {"history": {"resolution"}}    # columns hidden until the user shows them (Columns menu)
HISTORY_RESULTS = ("OK", "FAIL", "STOPPED", "MISSING", "EXISTS", "REPLACED", "RENAMED")


def status_view(src):
    view = src.get("view", "queue")
    return view if view in VIEWS else "queue"


def awaiting_review():
    """Files whose finished encode waits in the output folder, also from runs that are over,
    as [{"key", "at" (when the encode was finished), "size" (of the encode), "original_size"
    (or None), "bitrate" (overall bitrate of the original, or None), "enc_bitrate" (of the encode,
    estimated from its size and the original's duration), "state": "OK", "preset": id of the
    preset it was encoded with ("" if unknown)}],
    not dismissed. The scan is cached until the database or the output folder changes."""
    enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
    try:
        folder_version = enc_dir.stat().st_mtime_ns if enc_dir else 0
    except OSError:
        folder_version = 0

    def compute():
        encoded = enc.encoded_files(enc_dir)
        if not encoded:
            return []
        with closing(db()) as con:
            originals = {r[0]: r[1:] for r in con.execute(
                "SELECT key, size, bitrate, duration, video_codec, width, height FROM files WHERE status != 'h265'")
                if Path(r[0]).stem.lower() in encoded}
        out = []
        for k in sorted(originals, key=natural):
            try:
                st = (enc_dir / encoded[Path(k).stem.lower()]).stat()
            except OSError:
                continue
            size, bitrate, duration, codec, width, height = originals[k]
            out.append({"key": k, "at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "size": st.st_size, "original_size": size, "bitrate": bitrate, "duration": duration,
                        "video_codec": codec, "width": width, "height": height,
                        "enc_bitrate": encode_bitrate(st.st_size, duration), "state": "OK"})
        return out
    found = cached(("awaiting", str(enc_dir)), (enc.db_version(), folder_version), compute)
    dismissed = enc.dismissed_map()
    used = enc.encode_presets() if found else {}
    return [dict(f, preset=used.get(f["key"], "")) for f in found if dismissed.get(f["key"], "") < f["at"]]


def encode_bitrate(size, duration):
    """Overall bitrate of an encode, from its size and the original's duration (the encode
    isn't probed; its length is the original's)."""
    return int(size * 8 / duration) if size and duration else None


INFO_FIELDS = ("bitrate", "duration", "video_codec", "width", "height")


def file_info(keys, fields=INFO_FIELDS):
    """{key: {bitrate, duration, video_codec, width, height}} from the last scan."""
    keys, found = list(dict.fromkeys(k for k in keys if k)), {}
    with closing(db()) as con:
        for i in range(0, len(keys), 900):          # SQLite's limit of parameters per query
            part = keys[i:i + 900]
            found.update((r[0], dict(zip(fields, r[1:]))) for r in con.execute(
                f"SELECT key, {', '.join(fields)} FROM files WHERE key IN ({', '.join('?' * len(part))})", part))
    return found


def add_info(rows, key_of=lambda r: r["key"], fields=INFO_FIELDS):
    """Copy the scan data (bitrate, codec, resolution …) of each row's file into the row."""
    info = file_info([key_of(r) for r in rows], fields)
    empty = dict.fromkeys(fields)
    for r in rows:
        r.update(info.get(key_of(r)) or empty)
    return rows


def history_bitrates(rows):
    """Scan data per History entry: the original's for encode results, the replacing file's
    for replaces (the original isn't in the library any more)."""
    return add_info(rows, lambda r: r["new_key"] or r["key"])


def history_encodes(rows):
    """For the History rows of one page: the encode's bitrate where it still waits in the output folder."""
    enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
    encoded = enc.encoded_files(enc_dir)
    for r in rows:
        name = encoded.get(Path(r["key"]).stem.lower()) if r["status"] == "OK" else None
        try:
            r["enc_bitrate"] = encode_bitrate((enc_dir / name).stat().st_size, r["duration"]) if name else None
        except OSError:
            r["enc_bitrate"] = None


_KEPT_GEN = [0]


def kept_list():
    """enc.kept_originals(), kept for 30 seconds (walking the folder isn't free) and until
    something is deleted."""
    return cached("kept", (int(time.time() // 30), _KEPT_GEN[0]), enc.kept_originals)


def entry_parts(key, kept=False):
    """(where, file name) of a Status entry, shown on two lines: share and top folder (like
    enc.short()), or for a kept original (a path inside .replaced/) its folder."""
    parts = key.split("/")
    if kept:
        return (parts[-2] if len(parts) > 1 else ""), parts[-1]
    share = enc.SHARE_NAMES.get(parts[0], parts[0])
    return (f"{share} › {parts[1]}" if len(parts) > 2 else share), parts[-1]


def kept_where(row):
    """The folder of a kept original, with its share if the replace job is on record."""
    share = row["orig_key"].split("/", 1)[0]
    parts = [enc.SHARE_NAMES.get(share, share)] if share else []
    return " › ".join(parts + row["key"].split("/")[:-1])


def current_view(cur, items):
    """enc.current_progress() for the Status page's big block (template and live updates), or None:
    plus folder and file name, percentage with one digit, "starting" (HandBrake hasn't reported
    progress yet), the preset it is encoded with (preset_note: where it comes from, if nobody chose
    it) and the original's scan data as one line (source). items = enc.queue_items()."""
    if not cur:
        return None
    where, file = entry_parts(cur["key"])
    pct, fps = f"{float(cur['pct'] or 0):.1f}", f"{float(cur['fps']):.1f}" if cur["fps"] else None
    chosen = next((i["preset"] for i in items if i["state"] == "encoding"), "")
    default = share_preset(cur["key"])
    r = file_info([cur["key"]], (*INFO_FIELDS, "size")).get(cur["key"]) or {}
    source = [codec_name(r["video_codec"]) if r.get("video_codec") else "", res_label(r.get("width"), r.get("height")) or "",
              fmt_bitrate(r["bitrate"]) if r.get("bitrate") else "", fmt_size(r["size"]) if r.get("size") else ""]
    return dict(cur, short=enc.short(cur["key"]), where=where, file=file, pct=pct, fps=fps, starting=cur["pct"] is None,
                preset=presets.name_of(chosen) if chosen else default["name"],
                preset_note="" if chosen else "share's preset" if default["source"] == "share" else "default preset",
                source=" · ".join(p.replace(" ", "\u00a0") for p in source if p))


def queue_revision(items):
    """Changes whenever the Queue tab's list does (also when another browser moved an entry)."""
    return format(hash(tuple((i["key"], i["state"], i["run"], i["preset"]) for i in items)) & 0xffffffff, "x")


def kept_short(rel):
    parts = rel.split("/")
    return f"{parts[-2]} › {parts[-1]}" if len(parts) > 1 else rel


def kept_saved(items):
    """(bytes saved, of how many originals) by the replaces of the kept originals, as far as
    recorded (replaces since 3.13 store both sizes); None if none is recorded."""
    known = [o["saved"] for o in items if o.get("saved") is not None]
    return (sum(known), len(known)) if known else None


def kept_info(rows):
    """For the rows of one page: how big the replacing file is now, and whether it is still in
    the library (missing or offline ones aren't deleted without "Also when the replacement is
    missing", see originals_delete(); it may just have been renamed)."""
    roots = {}
    for r in rows:
        state, r["new_size"] = enc.replacement_state(r["new_key"], roots)
        r["warn"] = "plex" if state == "ok" and r.get("plex") == "failed" else "" if state == "ok" else state


def review_summary(rows):
    """One line above the Awaiting review tab: how much space replacing all its files saves."""
    if not rows:
        return ""
    known = [r for r in rows if r["original_size"]]
    before, after = sum(r["original_size"] for r in known), sum(r["size"] for r in known)
    text = f"{len(rows):,} encode{'' if len(rows) == 1 else 's'} awaiting review"
    if before:
        saved = before - after
        text += (f": {fmt_size(before)} of originals, {fmt_size(after)} encoded; replacing them saves "
                 f"{fmt_size(saved)} ({saved / before * 100:.0f} %)" if saved > 0
                 else f": the encodes are {fmt_size(-saved)} larger than their originals")
    return text


def list_summary(view, rows, counts, filtered):
    """The line above a Status list: what is in it (all matching rows, not only the page shown)."""
    n = len(rows)
    if view == "review":
        return review_summary(rows)
    if view == "originals":
        text = f"{n:,} original{'' if n == 1 else 's'} kept, {fmt_size(sum(r['size'] for r in rows))} in total"
        saved = kept_saved(rows)
        if saved:
            text += (f"; replacing them saved {fmt_size(saved[0])}" if saved[0] >= 0 else
                     f"; their replacements are {fmt_size(-saved[0])} larger")
            if saved[1] < n:
                text += f" (recorded for {saved[1]:,} of them)"
        return text + "."
    if filtered or not n:
        return f"{n:,} of {counts[view]:,} entries" if counts[view] else ""
    if view == "history":
        return f"{n:,} entr{'y' if n == 1 else 'ies'}"
    waiting = [r for r in rows if r["state"] == "waiting"]
    later = sum(1 for r in waiting if r["next_run"])
    parts = [f"{len(rows) - len(waiting)} encoding" if len(rows) > len(waiting) else ""]
    if later and len(waiting) > later:
        parts += [f"{len(waiting) - later:,} waiting in this run", f"{later:,} in the next run"]
    else:
        parts += [f"{later:,} in the next run" if later else f"{len(waiting):,} waiting" if waiting else ""]
    return " · ".join(p for p in parts if p)


def queue_rows(view, state):
    """All rows of a tab (before sorting and paging) and the counts shown in the tabs."""
    items = enc.queue_items()
    has_run = any(i["run"] for i in items)
    n = 0
    for item in items:                          # processing order of the run and queue
        if item["state"] != "removed":          # (removed entries are skipped: no place in the order)
            n += 1
        item["n"] = n if item["state"] != "removed" else ""
        item["next_run"] = has_run and not item["run"]      # waits for a new worker run
    # "All" is the real order: encoding and waiting; removed entries only with their own filter
    active = [i for i in items if i["state"] in (("removed",) if state == "removed" else ("encoding", "waiting"))]
    review = awaiting_review()
    history = enc.history_entries(state if view == "history" else "")
    kept = kept_list()
    counts = Counter(i["state"] for i in items)
    counts.update({"queue": counts["encoding"] + counts["waiting"], "review": len(review), "originals": len(kept),
                   "history": len(history) if view == "history" and not state else len(enc.history_entries())})
    if view == "review":
        return review, counts
    if view == "originals":
        used = enc.encode_presets()
        kept = add_info([dict(o, preset=used.get(o["orig_key"], "")) for o in kept], lambda o: o["new_key"])
        return kept, counts
    if view == "history":
        return history_bitrates(history), counts
    return add_info([i for i in active if not state or i["state"] == state], fields=(*INFO_FIELDS, "size")), counts


def matches(key, q):
    """True if every word of the search q is part of the key (folders and file name)."""
    key = key.lower()
    return all(word in key for word in q.lower().split())


def tab_rows(view, state="", q=""):
    """All rows of a tab matching its result filter and search, and the counts of the tabs."""
    shown, counts = queue_rows(view, state)
    if q.strip():
        shown = [r for r in shown if matches(r["key"], q)]
    return shown, counts


def queue_view(view="queue", state="", offset=0, sort=None, q="", limit=QUEUE_PAGE):
    """One tab of the Status page: counts for the tab labels and one page of rows (limit: more
    than a page when the page reloads a list with several pages open), optionally only one state
    or result, only entries matching the search q, sorted."""
    sort = sort or {}
    fields = VIEW_SORT[view]
    shown, counts = tab_rows(view, state, q)
    if sort:
        shown = sorted(shown, key=fields[sort["sort"]][1], reverse=sort["dir"] == "desc")
    # Waiting entries can be reordered in the queue's own order; a divider shows where the next run starts
    can_move = view == "queue" and not sort and not q.strip() and state in ("", "waiting")
    if can_move and any(i["run"] for i in shown):
        first = next((i for i in shown if i["next_run"] and i["state"] == "waiting"), None)
        if first:
            first["first_next"] = True
    page = shown[offset:offset + limit]
    names = {}
    rows = []
    for item in page:
        pid = item.get("preset")
        if pid and pid not in names:
            names[pid] = presets.name_of(pid)
        where, file = entry_parts(item["key"], kept=view == "originals")
        if view == "originals":
            where = kept_where(item)
        rows.append(dict(item, short=kept_short(item["key"]) if view == "originals" else enc.short(item["key"]),
                         where=where, file=file, preset_name=names.get(pid, "")))
    if view == "review":
        replace_info(rows)
    elif view == "history":
        history_encodes(rows)
        latest = {}                             # Replace… only on a file's latest result
        for r in rows:
            if r["at"] >= latest.get(r["key"], ""):
                latest[r["key"]] = r["at"]
        replace_info([r for r in rows if r["status"] == "OK" and r["at"] == latest[r["key"]]])
    elif view == "originals":
        kept_info(rows)
    nxt = offset + limit
    return {"rows": rows, "counts": counts, "shown_total": len(shown), "view": view,
            "more_url": url_for("status_queue", view=view, state=state, q=q or None, offset=nxt, **sort)
                        if nxt < len(shown) else None, "q": q, "hidden_default": HIDDEN_DEFAULT.get(view, set()),
            "states": enc.QUEUE_STATES, "state": state, "sort": sort, "can_move": can_move,
            "sort_links": {f: (url_for("status", view=view, state=state, q=q or None, **next_sort(f, sort)), sort_arrow(f, sort))
                           for f in fields},
            "fields": {f: v[0] for f, v in fields.items()},
            "keep_days": enc.history_keep_days(), "history_results": HISTORY_RESULTS,
            "summary": list_summary(view, shown, counts, bool(state or q.strip())),
            "kept_auto_days": enc.keep_originals_days(),
            "kept_blocked": view == "originals" and any(r["warn"] in enc.KEPT_BLOCKED for r in rows)}


def live_status():
    """Small snapshot for the Status page's live updates."""
    cur = enc.current_progress()
    items = enc.queue_items()
    states = Counter(i["state"] for i in items)
    stop = enc.stop_requested()
    held = enc.settle_pause({i["key"] for i in items if i["state"] in ("waiting", "encoding")})
    return {
        "current": current_view(cur, items),
        "stopping": stop[0] if stop and cur and stop[1] == cur["key"] else None,
        "paused": held is not None,
        "paused_held": held or 0,
        "can_stop": enc.worker_can_stop(),
        "can_hold": enc.worker_can_hold(),
        "counts": {"encoding": states["encoding"], "waiting": states["waiting"],
                   "queue": states["encoding"] + states["waiting"],
                   "review": len(awaiting_review()), "history": len(enc.history_entries()),
                   "originals": len(kept_list())},
        "queue_rev": queue_revision(items),
        "worker_wait": render_template("_worker_wait.html"),    # "" also while the "Not reachable" banner says it
        "waits": bool(enc.worker_wait()),
        "side": encode_view(cur),
        "scan": scan_view(),
        "scan_result": None if SCAN["running"] else {"summary": SCAN["summary"], "error": SCAN["error"]},
    }


BULK_REPLACE_MAX = replacelist.MAX_FILES        # files per replace or rename
check_replaces = replacelist.check              # also what the REST API checks
LEFT_OUT_SHOWN = 100                            # names shown per reason a chosen file isn't in the list


def list_answer(list_id):
    """The Replace panel's list with this id, or an answer (error) if it isn't this session's any more."""
    found = replacelist.get(list_id, session.get("csrf"))
    return found, None if found else ({"error": "This list isn't available any more.", "gone": True}, 410)


@app.route("/replace/list", methods=["POST"])
def replace_list():
    """Open a list for the Replace panel (JSON): the chosen files (key) and folders (folder, with the
    filters sent along) or, with all=1, every file with a finished encode. Answers at once; the
    names follow from replace_list_changes(). Chosen files that can't be replaced are in left_out,
    by reason. One file (one=1): also what is known about it and its encode."""
    enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
    try:
        encoded = replacelist.encodes(enc_dir)
    except OSError:
        encoded, enc_dir = {}, None
    if enc_dir is None:
        return {"error": "The output folder with the encodes can't be reached right now."}, 503
    unknown = []
    if request.form.get("all"):
        with closing(db()) as con:
            keys = [k for (k,) in con.execute("SELECT key FROM files WHERE status != 'h265'")
                    if replacelist.stem_of(k) in encoded]
        keys.sort(key=natural)
    else:
        folders = [f.strip("/") for f in request.form.getlist("folder")]
        keys, unknown, _ = select_files(request.form.getlist("key"), folders, file_filters(request.form))
        keys.sort(key=natural)
    pending = enc.pending_replaces()
    ready = [k for k in keys if k not in pending and replacelist.stem_of(k) in encoded]
    chosen = ready[:BULK_REPLACE_MAX]
    size_of = dict(replacelist.in_database(chosen, "key, size"))
    made = replacelist.create(session["csrf"], [(k, size_of.get(k), encoded[replacelist.stem_of(k)]) for k in chosen])
    out = [("being replaced already", [k for k in keys if k in pending]),
           ("without a finished encode", [k for k in keys if k not in pending and replacelist.stem_of(k) not in encoded]),
           ("no longer in the list of files (scan again)", unknown),
           (f"more than {BULK_REPLACE_MAX} at a time: replace these first, then the rest", ready[BULK_REPLACE_MAX:])]
    answer = {"id": made.id, "chosen": len(keys) + len(unknown), "all": bool(request.form.get("all")), "shares": enc.SHARE_NAMES,
              "languages": enc.languages_on(), "items": [dict(replacelist.public(i), size=i["size"], encoded=i["encoded"], enc_size=i["enc_size"])
                        for i in made.items.values()],
              "left_out": [{"reason": reason, "count": len(ks), "files": [enc.short(k) for k in ks[:LEFT_OUT_SHOWN]]}
                           for reason, ks in out if ks]}
    if request.form.get("one") and len(chosen) == 1:
        answer["about"] = replace_facts(chosen[0], encoded[replacelist.stem_of(chosen[0])])
    return answer


def replace_facts(key, encode):
    """What the panel shows of a single file: original, encode (its codec follows with the name),
    preset and when it was encoded."""
    info = file_info([key]).get(key) or {}
    preset = enc.encode_presets().get(key)
    bitrate = encode_bitrate(encode[1], info.get("duration"))
    return {"original": [t for t in (codec_name(info["video_codec"]) if info.get("video_codec") else None,
                                     res_label(info.get("width"), info.get("height")),
                                     fmt_bitrate(info["bitrate"]) if info.get("bitrate") else None) if t],
            "bitrate": fmt_bitrate(bitrate) if bitrate else None, "preset": presets.name_of(preset) if preset else None,
            "encoded": str(localtime(datetime.fromtimestamp(encode[2] / 1e9).strftime("%Y-%m-%d %H:%M")))}


@app.route("/replace/list/<list_id>")
def replace_list_changes(list_id):
    """What changed in a list since revision rev: suggested names as they get ready, problems
    found on the disk. first: numbers of the files wanted first (an opened folder)."""
    made, error = list_answer(list_id)
    if error:
        return error
    keys = list(made.items)
    first = [keys[int(n)] for n in request.args.get("first", "").split(",")[:50] if n.isdigit() and int(n) < len(keys)]
    found = replacelist.changes(made, request.args.get("rev", 0, type=int), first)
    for item in found["items"]:
        if item["video"]:
            codec, width, height = item["video"]
            item["video"] = [t for t in (codec_name(codec), res_label(width, height)) if t]
    return found


def sent_names():
    """[(key, new name)] of a request with key and new_name lists in the same order, or None."""
    keys, names = request.form.getlist("key"), [n.strip() for n in request.form.getlist("new_name")]
    return list(zip(keys, names)) if keys and len(keys) == len(names) <= BULK_REPLACE_MAX else None


@app.route("/replace/list/<list_id>/check", methods=["POST"])
def replace_list_check(list_id):
    """Whether edited names are taken in their folders: {"problems": {key: problem}}."""
    made, error = list_answer(list_id)
    return error or {"problems": replacelist.names_taken(made, sent_names() or [])}


@app.route("/replace/list/<list_id>/start", methods=["POST"])
def replace_list_start(list_id):
    """Replace files of the list (key and new_name lists in the same order). Every row is checked
    again; with any problem nothing is started (errors per key)."""
    made, error = list_answer(list_id)
    if error:
        return error
    result = replacelist.start(made, sent_names() or [], bool(request.form.get("keep_original")))
    if "jobs" not in result:
        return result, 400
    return {"started": len(result["jobs"])}


RENAME_PROBE_MAX = 1000                         # files probed per "Fix language tags…"


def rename_blockers():
    """{key: reason} of files whose name must not change now: an open replace, waiting or
    encoding in the queue (the worker reads them by name), or an encode awaiting review
    (it's matched to the original by name)."""
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    out = {k: "Being replaced." for k in enc.pending_replaces()}
    out.update({k: "In the queue." for k in enc.pending_keys()})
    return out, encoded


@app.route("/rename/preview", methods=["POST"])
def rename_preview():
    """Files of the selection whose language tag doesn't match their audio tracks (JSON), each
    with the corrected name (RENAME_LANGUAGES must be on). The tracks are read from the
    library with ffprobe, at most RENAME_PROBE_MAX files per request."""
    if not enc.languages_on():
        return {"error": "Turn on the language tag under Settings → Replace first."}, 400
    if not enc.FFPROBE:
        return {"error": "ffprobe isn't installed, so the audio tracks can't be read."}, 400
    form = request.form
    keys, _, _ = select_files(form.getlist("key"), [f.strip("/") for f in form.getlist("folder")], file_filters(form))
    blocked, encoded = rename_blockers()
    skipped = sum(1 for k in keys if k in blocked or Path(k).stem.lower() in encoded)
    keys = [k for k in keys if k not in blocked and Path(k).stem.lower() not in encoded]
    probed, keys = keys[:RENAME_PROBE_MAX], keys[RENAME_PROBE_MAX:]
    roots = {p: enc.first_existing(c) for p, c in enc.ROOT_CANDIDATES.items()}

    def look(key):
        root = roots.get(key.split("/", 1)[0])
        return enc.probe_tracks(root / key.split("/", 1)[1]) if root else {"error": "Share not reachable."}
    with ThreadPoolExecutor(enc.PROBE_WORKERS) as pool:
        found = list(pool.map(look, probed))
    items, unknown, same = [], 0, 0
    for key, tracks in zip(probed, found):
        name = key.rsplit("/", 1)[-1]
        tag, note = enc.language_tag(tracks)
        if tag is None:
            unknown += 1
            continue
        new = enc.apply_language(Path(name).stem, tag) + Path(name).suffix
        if new == name:
            same += 1
        elif len(items) < BULK_REPLACE_MAX:
            items.append({"key": key, "short": enc.short(key), "original": name, "suggested": new, "languages": note})
    n = len(items)
    parts = [f"{n:,} file{'' if n == 1 else 's'} with a language tag that doesn't match the audio." if n
             else "No file of the selection needs a different language tag."]
    if same:
        parts.append(f"{same:,} already match.")
    if unknown:
        parts.append(f"{unknown:,} without a language on their audio tracks stay as they are.")
    if skipped:
        parts.append(f"{skipped:,} in the queue, being replaced or with an encode awaiting review are left out.")
    if keys:
        parts.append(f"Only the first {RENAME_PROBE_MAX:,} files were checked; run it again for the rest.")
    if n >= BULK_REPLACE_MAX:
        parts.append(f"At most {BULK_REPLACE_MAX} at a time.")
    return {"items": items, "summary": " ".join(parts), "left_out": 0, "limit": BULK_REPLACE_MAX}


@app.route("/rename/bulk", methods=["POST"])
def rename_bulk():
    """Rename several files of the library (key and new_name lists in the same order), e.g. to
    fix their language tag. All rows are checked first; with any problem nothing is started."""
    if not enc.languages_on():
        return {"error": "Turn on the language tag under Settings → Replace first."}, 400
    keys, names = request.form.getlist("key"), [n.strip() for n in request.form.getlist("new_name")]
    if not keys or len(keys) != len(names) or len(keys) > BULK_REPLACE_MAX:
        return {"error": "Nothing to rename."}, 400
    known, _, _ = select_files(keys, [], {})
    blocked, encoded = rename_blockers()
    roots = {p: enc.first_existing(c) for p, c in enc.ROOT_CANDIDATES.items()}
    errors, targets = {}, set()
    for key, name in zip(keys, names):
        root = roots.get(key.split("/", 1)[0])
        folder = key.rsplit("/", 1)[0]
        problem = ("Unknown file. Scan again and retry." if key not in known else
                   blocked.get(key) or
                   ("Its encode is awaiting review: replace it first." if Path(key).stem.lower() in encoded else None) or
                   enc.check_new_name(name, key.rsplit("/", 1)[-1]) or
                   ("Same name as another file in this list." if (folder, name.lower()) in targets else None) or
                   ("A file with this name already exists in the folder." if root and name != key.rsplit("/", 1)[-1]
                    and (root / key.split("/", 1)[1]).with_name(name).exists() else None))
        if problem:
            errors[key] = problem
        targets.add((folder, name.lower()))
    if errors:
        return {"errors": errors}, 400
    return {"jobs": [{"key": k, "status_url": url_for("replace_state", job_id=enc.request_rename(k, n))}
                     for k, n in zip(keys, names)]}


@app.route("/replace/progress")
def replace_progress_json():
    """The replaces of the progress bar or, with list=, those started from a list of the Replace panel."""
    if "list" not in request.args:
        return replace_progress()
    made, error = list_answer(request.args["list"])
    return error or list_progress(made.jobs or [])


@app.route("/replace/<job_id>")
def replace_state(job_id):
    st = enc.replace_status(job_id)
    if st.get("state") == "done" and not st.get("synced"):
        if sync_replaces():
            st["synced"] = True
        else:
            st["message"] += " The list updates once the running scan is finished."
    return st


@app.route("/replace/cancel", methods=["POST"])
def replace_cancel():
    """Cancel replace jobs the worker hasn't started: the given job ids (id), those started from a
    list of the Replace panel (list), or with all=1 every waiting one. With json=1 the answer is JSON (progress bar), otherwise the page is
    shown again."""
    ids = None if request.form.get("all") else request.form.getlist("id")
    if request.form.get("list"):
        made, error = list_answer(request.form["list"])
        if error:
            return error
        ids = [i for i, _ in made.jobs or []]
    if ids == []:
        done, late = 0, 0
    else:
        done, late = enc.cancel_replaces(ids=ids)
    msg = (f"{done:,} replace{'' if done == 1 else 's'} cancelled; no file was moved." if done
           else "Nothing cancelled.")
    if late:
        msg += (f" {late:,} had already been started by the worker and can't be cancelled any more.")
    if request.form.get("json"):
        return {"ok": bool(done), "cancelled": done, "late": late, "message": msg}, 200 if done or not late else 409
    flash(msg, "ok" if done and not late else "warn" if done else "error")
    return safe_next(url_for("status", view="review"))


def delete_encodes(keys, requeue=False, preset=None):
    """Delete the finished encodes of these files (web UI and API); with requeue queue them again
    (preset None = the share's). Files with a pending replace or in the queue are left out.
    Returns {"deleted": keys, "freed": bytes, "queued": keys, "skipped": [(key, reason)]}."""
    with closing(db()) as con:
        marks = ", ".join("?" * len(keys))
        known = {k for (k,) in con.execute(f"SELECT key FROM files WHERE key IN ({marks})", keys)} if keys else set()
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    replacing, pending = enc.pending_replaces(), enc.pending_keys()
    names, skipped = {}, []
    for k in keys:
        name = encoded.get(Path(k).stem.lower())
        reason = ("unknown_key" if k not in known else "replace_pending" if k in replacing else
                  "queued" if k in pending else "no_encode" if not name else None)
        if reason:
            skipped.append((k, reason))
        else:
            names[k] = name
    deleted = enc.delete_encoded(names.values())
    gone = [k for k, n in names.items() if n in deleted]
    skipped += [(k, "no_encode") for k, n in names.items() if n not in deleted]
    queued = []
    if gone and requeue:
        queued = enc.write_batch(gone, preset)
        enc.unwait([k for k in gone if k not in queued])
    elif gone:
        enc.unwait(gone)
    return {"deleted": gone, "freed": sum(deleted.values()), "queued": list(queued), "skipped": skipped}


@app.route("/encodes/delete", methods=["POST"])
def encodes_delete():
    """Permanently delete the finished encodes of the selected files (key values) from the
    output folder; with requeue=1 queue the files again, with the chosen preset (preset, ""
    = the share's preset). Files with a pending replace or already in the queue are left out."""
    keys = list(dict.fromkeys(request.form.getlist("key")))
    requeue = request.form.get("requeue") == "1"
    preset = request.form.get("preset", "").strip() or None
    as_json = bool(request.form.get("json"))       # the Files page reloads only the folder

    def back(msg, kind):
        if as_json:
            return {"ok": kind != "error", "message": msg, "kind": kind}, 200 if kind != "error" else 400
        flash(msg, kind)
        return safe_next(url_for("status", view="review"))
    if requeue and preset and not presets.exists(preset):
        return back("Unknown preset.", "error")
    if not keys:
        return back("No entries selected.", "error")
    res = delete_encodes(keys, requeue, preset)
    gone, queued = res["deleted"], res["queued"]
    left = len(res["skipped"])
    if not gone:
        return back("Nothing deleted: no finished encode found for the selected files (or they are being "
                    "replaced or are already in the queue).", "error")
    msg = f"{len(gone):,} encode{'' if len(gone) == 1 else 's'} deleted, {fmt_size(res['freed'])} freed."
    if requeue:
        msg += f" {len(queued):,} file(s) queued again {preset_phrase(queued, preset)}."
    if left:
        msg += f" {left:,} left out (no encode in the output folder, a replace pending, or already queued)."
    return back(msg, "warn" if left else "ok")


@app.route("/status")
def status():
    cfg = enc.parse_config(enc.CONFIG_FILE) if enc.CONFIG_FILE.exists() else {}
    view = status_view(request.args)
    state = request.args.get("state", "")
    cur = enc.current_progress()
    stop = enc.stop_requested()
    return render_template("status.html", cur=current_view(cur, enc.queue_items()), waits=bool(enc.worker_wait()), paused=enc.settle_pause(), can_stop=enc.worker_can_stop(),
                           can_hold=enc.worker_can_hold(),
                           stopping=stop[0] if stop and cur and stop[1] == cur["key"] else None,
                           q=queue_view(view, state, sort=sort_state(request.args, f"queue:{view}", VIEW_SORT[view]),
                                        q=request.args.get("q", "")),
                           views=VIEWS, auto_interval=scan_interval(cfg), preset_list=preset_choices(),
                           auto_next=next_auto_scan(cfg), short=enc.short,
                           last_scan=enc.last_scan())


@app.route("/status/live")
def status_live():
    return live_status()


@app.route("/status/queue")
def status_queue():
    """One page of rows of a tab (for "Show more", the filter and refreshing; limit = as many rows as are open)."""
    view = status_view(request.args)
    state = request.args.get("state", "")
    offset = max(request.args.get("offset", 0, type=int), 0)
    limit = min(max(request.args.get("limit", QUEUE_PAGE, type=int), QUEUE_PAGE), QUEUE_RELOAD_MAX)
    data = queue_view(view, state, offset, sort_args(request.args, VIEW_SORT[view]), request.args.get("q", ""), limit)
    resp = app.make_response(render_template("_queue_rows.html", **data))
    resp.headers["X-Next"] = data["more_url"] or ""
    resp.headers["X-Shown-Total"] = str(data["shown_total"])
    resp.headers["X-Summary"] = urllib.parse.quote(data["summary"])
    return resp


@app.route("/status/keys")
def status_keys():
    """Every entry of a tab that matches its filter and search ("Select all N matching"): keys,
    and for kept originals their sizes (for the confirmation)."""
    view = status_view(request.args)
    rows, _ = tab_rows(view, request.args.get("state", ""), request.args.get("q", ""))
    if view == "queue":
        rows = [r for r in rows if r["state"] == "waiting"]         # only waiting entries can be selected
    return {"keys": [r["key"] for r in rows],
            "sizes": [r["size"] for r in rows] if view == "originals" else None}


@app.route("/queue/remove", methods=["POST"])
def queue_remove():
    """Remove waiting entries from the queue: the selected ones, or with all=1 every one.
    With json=1 the answer is JSON, like for the other buttons of the page (answer())."""
    keys = None if request.form.get("all") else request.form.getlist("key")
    if keys == []:
        return answer("No entries selected.", "error", url_for("status"))
    removed = enc.remove_queued(keys)
    return answer(f"{len(removed):,} entr{'y' if len(removed) == 1 else 'ies'} removed from the queue."
                  if removed else "Nothing removed: the entries aren't waiting any more.", "ok" if removed else "error",
                  url_for("status"))


@app.route("/queue/move", methods=["POST"])
def queue_move():
    """Change the order of waiting entries: op = top, bottom, up, down (for the given keys)
    or before (in front of `target`, "" = at the end). With json=1 the answer is JSON
    for the page's drag and arrow buttons, otherwise the page is shown again."""
    op = request.form.get("op", "")
    if op not in enc.MOVES:
        abort(400, "Unknown move.")
    keys = request.form.getlist("key")
    waiting = [i["key"] for i in enc.queue_items() if i["state"] == "waiting"]
    moved = [k for k in keys if k in waiting]
    if not moved:
        ok, msg = False, "Nothing moved: the entries aren't waiting any more." if keys else "No entries selected."
    else:
        n = enc.reorder_queued(enc.moved_order(waiting, op, moved, request.form.get("target", "")))
        ok, msg = True, (f"{len(set(moved)):,} entr{'y' if len(set(moved)) == 1 else 'ies'} moved." if n
                         else "Already in that place.")
    return answer(msg, "ok" if ok else "error", url_for("status"))


@app.route("/status/dismiss", methods=["POST"])
def status_dismiss():
    """Hide entries of the Status page (they stay on disk): the selected keys, all=1 for
    everything the tab shows (with its result filter), or older_than=N days (History)."""
    view, state = status_view(request.form), request.form.get("state", "")
    older = request.form.get("older_than", "")
    if older:
        if not older.isdigit():
            abort(400, "Invalid number of days.")
        rows = enc.history_entries(state, older_than=int(older))
        upto = {}
        for r in rows:                              # hide each file up to its newest old entry only
            upto[r["key"]] = max(upto.get(r["key"], ""), r["at"])
        enc.dismiss(upto, upto)
        n = len(upto)
    else:
        if request.form.get("all"):              # everything the tab shows, with its filter and search
            keys = [r["key"] for r in tab_rows(view if view in ("review", "history") else "history", state,
                                                request.form.get("q", ""))[0]]
        else:
            keys = request.form.getlist("key")
        if not keys:
            return answer("No entries selected.", "error", url_for("status", view=view))
        enc.dismiss(keys)
        n = len(set(keys))
    return answer(f"{n:,} entr{'y' if n == 1 else 'ies'} hidden." if n else "Nothing to hide.", "ok" if n else "error",
                  url_for("status", view=view))


@app.route("/originals/delete", methods=["POST"])
def originals_delete():
    """Permanently delete kept originals: the selected ones (paths inside .replaced/), or
    with older_than=N all that were kept for more than N days. An original whose replacement
    is missing or can't be checked is kept unless force=1 (selected ones only)."""
    older = request.form.get("older_than", "")
    if older:
        if not older.isdigit() or int(older) < 1:
            abort(400, "Invalid number of days.")
        count, freed, held = enc.purge_kept(int(older))
    else:
        keys = set(request.form.getlist("key"))
        if not keys:
            return answer("No entries selected.", "error", url_for("status", view="originals"))
        ok, held = enc.split_kept([o for o in enc.kept_originals() if o["key"] in keys],
                                  force=request.form.get("force") == "1")
        count, freed = enc.delete_kept([o["key"] for o in ok])
        held = len(held)
    _KEPT_GEN[0] += 1
    msg = f"{count:,} original{'' if count == 1 else 's'} deleted, {fmt_size(freed)} freed." if count else "Nothing deleted."
    if held:
        msg += (f" {held:,} kept because the file that replaced {'it' if held == 1 else 'them'} is no longer in the "
                "library or its share can't be reached. To delete them anyway, tick them and \"Also when the replacement "
                "is missing\".")
    elif not count:
        msg = "Nothing deleted: no matching originals found."
    return answer(msg, "ok" if count and not held else "warn" if count or held else "error", url_for("status", view="originals"))


@app.route("/queue/again", methods=["POST"])
def queue_again():
    """Queue files whose last encode failed or was stopped again, with the preset they had."""
    keys = request.form.getlist("key")
    if not keys:
        return answer("No entries selected.", "error", url_for("status", view="history"))
    queued, left = enc.requeue(keys)
    msg = f"{len(queued):,} file(s) queued again." if queued else "Nothing queued."
    if left:
        msg += f" {left:,} not queued (only failed or stopped files that are still in the library and not queued yet)."
    return answer(msg, "ok" if queued else "error", url_for("status", view="history"))


@app.route("/encode/stop", methods=["POST"])
def encode_stop():
    """Stop the running encode: mode=skip goes on with the next file, mode=all pauses the queue."""
    mode, key = request.form.get("mode", ""), request.form.get("key", "")
    problem = enc.request_stop(mode, key)
    if problem:
        return answer(f"Nothing stopped: {problem}", "error", url_for("status"))
    return answer(f"Stopping {enc.short(key)} …" + (" The rest of the queue will be paused." if mode == "all" else
                  " The worker goes on with the next file.") + " This takes a few seconds.", "ok", url_for("status"))


@app.route("/encode/hold", methods=["POST"])
def encode_hold():
    """Pause (hold=1) or continue (hold=0) the running encode; json=1 answers {"ok", "message"}."""
    key, hold = request.form.get("key", ""), request.form.get("hold") == "1"
    problem = enc.request_hold(key, hold)
    msg = (f"Nothing {'paused' if hold else 'continued'}: {problem}" if problem else
           f"{'Pausing' if hold else 'Continuing'} {enc.short(key)} … this takes a few seconds.")
    if request.form.get("json"):
        return {"ok": not problem, "message": msg}, 409 if problem else 200
    flash(msg, "error" if problem else "ok")
    return redirect(url_for("status"))


@app.route("/encode/resume", methods=["POST"])
def encode_resume():
    enc.resume_queue()
    return answer("Queue resumed. The worker starts within a minute.", "ok", url_for("status"))


@app.route("/results/clear", methods=["POST"])
def results_clear():
    n = enc.clear_results()
    return answer(f"History data deleted ({n:,} result(s)).", "ok", url_for("status", view="history"))


@app.route("/scan", methods=["POST"])
def start_scan():
    """Scan all shares (new or changed files only), or with share=shareN one share:
    an initial scan of a new share, or with share=shareN:force a full rescan that
    re-reads every file of the share with ffprobe."""
    if g.config_error:
        flash(g.config_error, "error")
        return redirect(url_for("settings", section="library"))
    path = request.form.get("path", "").strip().strip("/")
    if path:                                    # one file or folder: re-read it with ffprobe
        if path.split("/", 1)[0] not in enc.ROOT_CANDIDATES or ".." in path.split("/"):
            abort(400, "Unknown file or folder.")
        thread = start_background_scan(f"Check of {enc.short(path) if '/' in path else enc.SHARE_NAMES[path]}",
                                       force=True, path=path)
    else:
        prefix, _, mode = request.form.get("share", "").partition(":")
        if prefix and prefix not in enc.ROOT_CANDIDATES:
            abort(400, "Unknown share.")
        only, force = ([prefix] if prefix else None), mode == "force"
        name = enc.SHARE_NAMES.get(prefix, prefix)
        label = f"{'Full rescan' if force else 'Scan'} of {name}" if prefix else "Scan of all shares"
        thread = start_background_scan(label, only, force)
    wants_json = request.accept_mimetypes.best == "application/json"
    if thread is None:
        if wants_json:
            return {"done": False, "error": "A scan is already running. Try again when it's finished."}, 409
        flash("A scan is already running.", "error")
        return safe_next(url_for("status"))
    if path:
        thread.join(timeout=15)                 # small checks finish right away; show their result
        if wants_json:
            return {"done": not SCAN["running"], "message": SCAN["summary"] if not SCAN["running"] else
                    f"{SCAN['label']} is still running (large folder) – see the Status page.",
                    "error": SCAN["error"]}
        if SCAN["running"]:
            flash(f"{SCAN['label']} is still running – see the Status page.", "ok")
        elif SCAN["error"]:
            flash(SCAN["error"], "error")
        else:
            flash(SCAN["summary"], "ok")
    else:
        flash(f"{SCAN['label']} started. Files are read with ffprobe, which can take a while"
              + (" (about 0.1 s per file)." if force or prefix else "."), "ok")
    return safe_next(url_for("status"))


# ─── Stats ────────────────────────────────────────────────────────────────────

CLASS_SERIES = [("good", "Optimized (H.265, AV1)"), ("other", "Other codecs"), ("unknown", "Not probed")]
GB = 1024 ** 3
BITRATE_BINS = [(0, 2, "< 2"), (2, 4, "2–4"), (4, 8, "4–8"), (8, 15, "8–15"),
                (15, 25, "15–25"), (25, 40, "25–40"), (40, math.inf, "≥ 40")]       # Mbit/s
SIZE_BINS = [(0, 1, "< 1"), (1, 2, "1–2"), (2, 4, "2–4"), (4, 8, "4–8"),
             (8, 15, "8–15"), (15, 30, "15–30"), (30, math.inf, "≥ 30")]           # GB


def nice_ceil(v):
    """Round up to 1, 2, 2.5 or 5 × 10^n for a clean axis maximum."""
    if v <= 0:
        return 1
    exp = 10 ** math.floor(math.log10(v))
    return next(m * exp for m in (1, 2, 2.5, 5, 10) if m * exp >= v)


def chart(title, subtitle, kind, unit, series, rows):
    """rows: [(label, {series_key: value})]. Adds widths and display values for the template.
    kind: bars (horizontal) or columns (vertical); unit: count or size."""
    fmt = fmt_count if unit == "count" else fmt_size
    used = [(k, name) for k, name in series if any(v.get(k) for _, v in rows)]
    totals = [sum(v.values()) for _, v in rows]
    top = max(totals, default=0)
    axis_max = nice_ceil(top) if kind == "columns" and unit == "count" else top or 1
    out = []
    for (label, values), total in zip(rows, totals):
        segs = [{"cls": k, "series": name, "value": values.get(k, 0), "display": fmt(values.get(k, 0)),
                 "pct": values.get(k, 0) / axis_max * 100,
                 "share": values.get(k, 0) / total * 100 if total else 0}
                for k, name in used if values.get(k)]
        out.append({"label": label, "segments": segs, "total": total, "display": fmt(total),
                    "pct": total / axis_max * 100})
    ticks = [(fmt(round(axis_max * f)), f * 100) for f in (0, 0.5, 1)] if kind == "columns" else []
    return {"title": title, "subtitle": subtitle, "kind": kind, "series": used, "rows": out,
            "ticks": ticks, "id": re.sub(r"\W+", "-", title.lower())}


def bin_case(column, bins, scale):
    """SQL CASE that returns the index of the bin (lo <= value/scale < hi), -1 for no value."""
    parts = [f"WHEN {column} < {hi * scale} THEN {i}" for i, (_, hi, _) in enumerate(bins) if hi != math.inf]
    return f"CASE WHEN {column} IS NULL OR {column} = 0 THEN -1 {' '.join(parts)} ELSE {len(bins) - 1} END"


RES_CASE = ("CASE WHEN width IS NULL OR height IS NULL THEN 'Unknown' "
            "WHEN width >= 3200 OR height >= 1800 THEN '2160p (4K)' "
            "WHEN width >= 1800 OR height >= 1000 THEN '1080p' "
            "WHEN width >= 1200 OR height >= 700 THEN '720p' ELSE 'SD' END")


def fun_fact(disk=None):
    """One fun fact about the library (funfacts.py), a different one on every page view. The
    numbers are gathered once and kept until the database or the replace results change
    (and at least once a day: some facts count from today); the sentences are made per view,
    because the facts about free space (disk = disk_view()) change without the database."""
    def compute():
        sizes = []
        for f in enc.REPLACE_DONE.glob("*.json") if enc.REPLACE_DONE.exists() else []:
            try:
                job = json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if job.get("state") == "done" and len(job.get("sizes") or []) == 2:
                sizes.append(job["sizes"])
        with closing(db()) as con:
            encoded = con.execute("SELECT COUNT(DISTINCT key) FROM results WHERE status = 'OK'").fetchone()[0]
            return funfacts.gather(con, enc.OPTIMIZED_CODECS, enc.SHARE_NAMES, encoded, sizes)
    try:
        done_version = enc.REPLACE_DONE.stat().st_mtime_ns
    except OSError:
        done_version = 0
    numbers = cached("funfacts", (enc.db_version(), done_version, datetime.now().date()), compute)
    facts = funfacts.facts(numbers, fmt_size, disk)
    if not facts:
        return None
    last = session.get("fact")
    pick = random.choice([i for i in range(len(facts)) if i != last] or [0])
    session["fact"] = pick
    return facts[pick]


@app.route("/stats")
def stats():
    """All numbers are counted by SQLite in one grouped query (a few thousand groups instead
    of every file), so the page stays fast with large libraries."""
    if g.config_error:
        return render_template("stats.html", charts=[], tiles=None)
    charts, tiles = cached("stats", (enc.db_version(), tuple(sorted(enc.SHARE_NAMES.items()))), stats_data)
    if tiles is None:
        return render_template("stats.html", charts=[], tiles=None)
    disk = disk_view()
    return render_template("stats.html", charts=charts, tiles=tiles, last_scan=enc.last_scan(), disk=disk,
                           fact=fun_fact(disk))


def stats_data():
    """(charts, tiles) of the Stats page, or ([], None) for an empty library. Kept by stats()
    until the database changes: the grouped query is the slowest part of any page."""
    with closing(db()) as con:
        groups = con.execute(f"""
            SELECT video_codec, {bin_case('bitrate', BITRATE_BINS, 1e6)}, {bin_case('size', SIZE_BINS, GB)},
                   {RES_CASE}, substr(key, 1, instr(key, '/') - 1), status, COUNT(*), COALESCE(SUM(size), 0)
            FROM files GROUP BY 1, 2, 3, 4, 5, 6""").fetchall()
        if not groups:
            return [], None
        good = sorted(enc.OPTIMIZED_CODECS)
        marks = ", ".join("?" * len(good))

        def median_bitrate(where):
            n = con.execute(f"SELECT COUNT(*) FROM files WHERE bitrate > 0 AND {where}", good).fetchone()[0]
            row = con.execute(f"SELECT bitrate FROM files WHERE bitrate > 0 AND {where} ORDER BY bitrate "
                              f"LIMIT 1 OFFSET ?", good + [n // 2]).fetchone() if n else None
            return row[0] if row else None
        median_good = median_bitrate(f"video_codec IN ({marks})")
        median_other = median_bitrate(f"video_codec IS NOT NULL AND video_codec NOT IN ({marks})")

    by_codec_n, by_codec_size = Counter(), Counter()
    bitrate, size, res = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    sections, status = defaultdict(Counter), Counter()
    no_bitrate = videos = total_size = good_count = other_count = good_size = other_size = 0
    for codec, bb, sb, rc, prefix, st, n, total in groups:
        cls = codec_class(codec)
        codec = codec or UNKNOWN_CODEC
        videos += n
        total_size += total
        by_codec_n[codec] += n
        by_codec_size[codec] += total
        if bb < 0:
            no_bitrate += n
        else:
            bitrate[BITRATE_BINS[bb][2]][cls] += n
        size[SIZE_BINS[max(sb, 0)][2]][cls] += n
        res[rc][cls] += n
        sections[enc.SHARE_NAMES.get(prefix, prefix)][cls] += total
        status[st] += n
        if cls == "good":
            good_count, good_size = good_count + n, good_size + total
        elif cls == "other":
            other_count, other_size = other_count + n, other_size + total

    def codec_rows(counter):
        return [(codec_name(c), {codec_class(c): v}) for c, v in counter.most_common()]

    res_order = ["2160p (4K)", "1080p", "720p", "SD", "Unknown"]
    charts = [
        chart("Files by codec", "Number of files per video codec", "bars", "count",
              CLASS_SERIES, codec_rows(by_codec_n)),
        chart("Storage by codec", "Total file size per video codec", "bars", "size",
              CLASS_SERIES, codec_rows(by_codec_size)),
        chart("Bitrate distribution", "Number of files per overall bitrate range, in Mbit/s"
              + (f" ({no_bitrate} file(s) without bitrate not shown)" if no_bitrate else ""),
              "columns", "count", CLASS_SERIES, [(lbl, bitrate.get(lbl, {})) for _, _, lbl in BITRATE_BINS]),
        chart("File size distribution", "Number of files per size range, in GB", "columns", "count",
              CLASS_SERIES, [(lbl, size.get(lbl, {})) for _, _, lbl in SIZE_BINS]),
        chart("Resolution", "Number of files per resolution", "bars", "count",
              CLASS_SERIES, [(r_, res[r_]) for r_ in res_order if r_ in res]),
        chart("Storage by share", "Total file size per share", "bars", "size",
              CLASS_SERIES, sorted(sections.items())),
        chart("Status", "Number of files per status after the last scan", "bars", "count",
              [("single", "Files")],
              [(enc.STATUS_LABELS.get(s_, s_), {"single": n}) for s_, n in status.most_common()]),
    ]

    tiles = {
        "videos": videos, "total_size": total_size,
        "good_share": good_size / total_size * 100 if total_size else 0,
        "good_count": good_count, "other_count": other_count, "other_size": other_size,
        "median_good": median_good, "median_other": median_other,
    }
    return charts, tiles


# ─── Presets ──────────────────────────────────────────────────────────────────

def preset_usage():
    """Preset id -> names of the shares that use it (DEFAULT_PRESET for shares without one)."""
    cfg = enc.parse_config(enc.CONFIG_FILE) if enc.CONFIG_FILE.exists() else {}
    usage = {}
    for sh in enc.shares(cfg):
        usage.setdefault(sh["preset"] or cfg.get("DEFAULT_PRESET", ""), []).append(sh["name"])
    return usage, cfg.get("DEFAULT_PRESET", "")


@app.route("/presets")
def presets_page():
    usage, default = preset_usage()
    rows = [{"id": pid, "name": p.get("PresetName", pid), "description": p.get("PresetDescription", ""),
             "summary": presets.summary(p), "shares": usage.get(pid, []), "default": pid == default}
            for pid, p in presets.all_presets()]
    builtins = {}
    for category, name, description in presets.builtin_presets():
        builtins.setdefault(category, []).append((name, description))
    return render_template("presets.html", rows=rows, builtins=builtins, caps=presets.capabilities())


@app.route("/presets/new", methods=["POST"])
def preset_new():
    source, name = request.form.get("source"), request.form.get("name", "").strip()
    try:
        if source == "builtin":
            builtin = request.form.get("builtin", "")
            preset = presets.from_builtin(builtin, name or builtin)
        elif source == "copy":
            preset = presets.load(request.form.get("copy", ""))
            preset["PresetName"] = name or f"{preset['PresetName']} (copy)"
        elif source == "import":
            upload = request.files.get("file")
            if not upload or not upload.filename:
                raise presets.PresetError("Choose a preset file to import.")
            ids = presets.import_data(upload.read())
            flash(f"Imported {len(ids)} preset(s).", "ok")
            return redirect(url_for("preset_edit", pid=ids[0]) if len(ids) == 1 else url_for("presets_page"))
        else:
            abort(400)
        pid = presets.new_id(preset["PresetName"])
        presets.save(pid, dict(preset, Default=False))
    except presets.PresetError as e:
        flash(str(e), "error")
        return redirect(url_for("presets_page"))
    flash(f"Preset \"{preset['PresetName']}\" created.", "ok")
    return redirect(url_for("preset_edit", pid=pid))


@app.route("/presets/<pid>", methods=["GET", "POST"])
def preset_edit(pid):
    if not presets.exists(pid):
        abort(404)
    preset, error, json_text, new = presets.load(pid), None, None, None
    caps, remote = presets.editor_capabilities(encodes_here())   # the HandBrakeCLI that encodes
    if request.method == "POST":
        try:
            if request.form.get("mode") == "json":
                json_text = request.form.get("json", "")
                try:
                    new = json.loads(json_text)
                except ValueError as e:
                    raise presets.PresetError(f"Invalid JSON: {e}")
                if isinstance(new, dict) and isinstance(new.get("PresetList"), list) and new["PresetList"]:
                    new = new["PresetList"][0]         # a whole export file was pasted
            else:
                new = presets.apply_form(preset, request.form, caps)
            presets.check(new)
            problem = presets.verify(new, caps, remote)
            if problem:
                raise presets.PresetError(problem)
            presets.save(pid, new)
            flash(f"Preset \"{new['PresetName']}\" saved.", "ok")
            return redirect(url_for("preset_edit", pid=pid))
        except (presets.PresetError, ValueError, TypeError) as e:
            error = str(e)
    usage, default = preset_usage()
    shown = new if error and new and request.form.get("mode") != "json" else preset   # keep the user's input on errors
    tabs, tracks, track_template = presets.editor(shown, caps)
    return render_template(
        "preset_edit.html", pid=pid, p=preset, caps=caps, error=error, tabs=tabs, tracks=tracks, remote=remote, tab_icons=TAB_ICONS,
        compat=presets.compatibility(shown, caps, remote, presets.file_format(pid)),
        track_template=track_template, json_text=json_text or json.dumps(preset, indent=2, ensure_ascii=False),
        shares=usage.get(pid, []), is_default=pid == default)


def encodes_here():
    """True if this machine's HandBrakeCLI is the one that encodes: always natively, in
    Docker only with WORKER_ENABLED (the environment variable wins, like for the worker)."""
    if not Path("/.dockerenv").exists():
        return True
    value = os.environ.get("WORKER_ENABLED") or raw_config().get("WORKER_ENABLED") or "1"
    return value.strip() == "1"


@app.route("/presets/<pid>/export")
def preset_export(pid):
    if not presets.exists(pid):
        abort(404)
    name = re.sub(r"[^\w.-]+", "_", presets.name_of(pid))
    return Response(presets.export_bytes(pid), mimetype="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}.json"'})


@app.route("/presets/<pid>/default", methods=["POST"])
def preset_default(pid):
    if not presets.exists(pid):
        abort(404)
    enc.write_config({"DEFAULT_PRESET": pid})
    flash(f"\"{presets.name_of(pid)}\" is now the default preset.", "ok")
    return redirect(url_for("presets_page"))


@app.route("/presets/<pid>/delete", methods=["POST"])
def preset_delete(pid):
    if not presets.exists(pid):
        abort(404)
    usage, default = preset_usage()
    name = presets.name_of(pid)
    if pid == default:
        flash(f"\"{name}\" is the default preset. Choose another default first.", "error")
    elif usage.get(pid):
        flash(f"\"{name}\" is used by {', '.join(usage[pid])}. Change their preset first.", "error")
    elif any(p == pid for _, p in enc.queued_entries()):
        flash(f"\"{name}\" is used by files in the queue. Wait until they're encoded.", "error")
    else:
        presets.delete(pid)
        flash(f"Preset \"{name}\" deleted.", "ok")
    return redirect(url_for("presets_page"))


def range_row(label="", spec="", orig=None):
    """A row of the date filter editor: label, newer/older amount and unit, the spec it had."""
    newer, older = parse_spec(spec) or (None, None)
    return {"label": label, "newer_n": newer[0] if newer else "", "newer_u": newer[1] if newer else "d",
            "older_n": older[0] if older else "", "older_u": older[1] if older else "d",
            "orig": spec if orig is None else orig, "error": ""}


def files_settings_context(rows=None, form=None):
    """What Settings -> Pages shows: the default filters with their choices and the
    date filter rows (rows/form: the submitted ones, when saving failed)."""
    defaults = file_filters(MultiDict([(k[2:], v) for k, v in form.items(multi=True) if k.startswith("d_")])) \
        if form is not None else default_filters()
    codecs = library_summary()[3] if not g.config_error else []
    singles = [c for c, _ in codecs if c != UNKNOWN_CODEC]
    singles += [c for c in defaults.get("codec", []) if c not in CODEC_GROUPS and c != UNKNOWN_CODEC and c not in singles]
    ranges = added_filters()
    if defaults.get("added") and defaults["added"] not in dict(ranges):
        ranges.append((defaults["added"], added_label(defaults["added"])))
    return {"defaults": defaults, "codec_groups": [("group:good", CODEC_GROUPS["group:good"], "good"), ("group:other", CODEC_GROUPS["group:other"], "other"),
                                                   (UNKNOWN_CODEC, "Not probed", "unknown")],
            "codecs": singles, "statuses": enc.STATUS_LABELS, "ranges": ranges, "units": ADDED_UNITS,
            "rows": rows if rows is not None else [range_row(label, spec) for spec, label in added_filters()]}


LABEL_BAD_RE = re.compile(r'[;=]')


def files_settings_form(form):
    """Parse and check the Files page part of Settings -> Pages. Returns (config updates, errors, rows)."""
    rows, errors, specs = [], {}, {}
    cols = [form.getlist(k) for k in ("r_label", "r_newer_n", "r_newer_u", "r_older_n", "r_older_u", "r_orig")]
    for label, newer_n, newer_u, older_n, older_u, orig in zip(*cols):
        label, newer_n, older_n = label.strip(), newer_n.strip(), older_n.strip()
        row = {"label": label, "newer_n": newer_n, "newer_u": newer_u, "older_n": older_n, "older_u": older_u,
               "orig": orig, "error": ""}
        if not (label or newer_n or older_n):
            continue                            # an empty row (the blank one at the end, or a cleared one)
        rows.append(row)
        nums = [n for n in (newer_n, older_n) if n]
        if any(not re.fullmatch(r"[1-9]\d{0,3}", n) for n in nums):
            row["error"] = "Enter whole numbers from 1 to 9999."
        elif not nums:
            row["error"] = "Enter \u201cnewer than\u201d, \u201colder than\u201d or both."
        elif newer_u not in ADDED_UNITS or older_u not in ADDED_UNITS:
            row["error"] = "Choose a unit."
        else:
            spec = (f"{newer_n}{newer_u}" if newer_n else "") + (f"-{older_n}{older_u}" if older_n else "")
            if not parse_spec(spec):
                row["error"] = ("\u201cNewer than\u201d must be the longer time, e.g. newer than 3 months "
                                "and older than 1 month.")
            elif LABEL_BAD_RE.search(label) or FORBIDDEN_RE.search(label):
                row["error"] = 'Labels can\'t contain ; = " ` \\ or $.'
            elif len(label) > 40:
                row["error"] = "Keep the label to 40 characters."
            else:
                spec = make_spec(*parse_spec(spec))
                if spec in specs.values():
                    row["error"] = "Another filter has the same range."
                specs[id(row)] = spec
                row["spec"] = spec
                row["label"] = label or spec_label(spec)
        if row["error"]:
            errors["rows"] = "Some date filters need a fix (see below)."
    # Default filters; a default date filter follows its row when the range was edited
    picked = MultiDict([(k[2:], v) for k, v in form.items(multi=True) if k.startswith("d_")])
    added = picked.get("added", "")
    renamed = {r["orig"]: r.get("spec") for r in rows if r["orig"]}
    if added in renamed:
        added = renamed[added] or ""
    elif added and added not in renamed.values():
        added = ""                              # its filter was deleted
    picked.setlist("added", [added] if added else [])
    defaults = file_filters(picked)
    query = urllib.parse.urlencode([(k, v) for k in ("codec", "status", "added")
                                    for v in (defaults.get(k) if isinstance(defaults.get(k), list) else [defaults[k]] if defaults.get(k) else [])])
    updates = {"ADDED_FILTERS": ";".join(f"{r['label']}={r['spec']}" for r in rows if r.get("spec")),
               "FILES_DEFAULT_FILTERS": query}
    return updates, errors, rows


def setting_applies(s):
    """False for settings that mean nothing on this machine (Docker-only ones natively)."""
    return not s.get("docker") or Path("/.dockerenv").exists()


def page_fields(section):
    """[(panel title, [settings])] of a settings page, without the ones that don't apply here."""
    return [(title, fields) for title, fields in ((t, [s for s in f if setting_applies(s)]) for t, f in SETTINGS_PAGES[section][2])
            if fields]


def setting_locks():
    """Settings that can't be changed right now: key -> reason shown on the field."""
    locks = {}
    if not other_sign_in_methods() and setting("AUTH_PASSWORD_LOGIN") != "0":
        locks["AUTH_PASSWORD_LOGIN"] = ("Password login is the only working sign-in method, so it stays on. "
                                        "Set up single sign-on below and sign in with it once; then it can be turned off.")
    return locks


SECRET_KEYS = ("TOKEN", "SECRET", "PASSWORD")


def shown_env(key, value):
    """An environment value as pages may show it: secrets only as "(set)"."""
    return "(set)" if key != "AUTH_PASSWORD_LOGIN" and any(w in key for w in SECRET_KEYS) else value


def stored_oidc():
    """Issuer, client ID and secret as stored in config.env."""
    full = enc.parse_config(enc.CONFIG_FILE) if enc.CONFIG_FILE.exists() else {}
    return (full.get("AUTH_OIDC_ISSUER", "").rstrip("/"), full.get("AUTH_OIDC_CLIENT_ID", ""),
            full.get("AUTH_OIDC_CLIENT_SECRET", ""))


def oidc_secret_for(issuer, client_id, secret=""):
    """The client secret to use: the one entered, else the stored one, but only for the provider
    and client it was entered for (so a changed issuer never receives it)."""
    if secret:
        return secret
    if "AUTH_OIDC_CLIENT_SECRET" in os.environ:
        return os.environ["AUTH_OIDC_CLIENT_SECRET"].strip()
    old_issuer, old_client, old_secret = stored_oidc()
    return old_secret if old_secret and issuer.rstrip("/") == old_issuer and client_id == old_client else ""


def oidc_secret_rule(updates, errors):
    """Like the Plex token: a stored secret stays only with the issuer and client ID it was entered for."""
    if "AUTH_OIDC_CLIENT_SECRET" in updates or "AUTH_OIDC_CLIENT_SECRET" in os.environ:
        return
    old_issuer, old_client, old_secret = stored_oidc()
    issuer = updates.get("AUTH_OIDC_ISSUER", old_issuer).rstrip("/")
    client = updates.get("AUTH_OIDC_CLIENT_ID", old_client)
    if old_secret and (issuer != old_issuer or client != old_client):
        errors["AUTH_OIDC_CLIENT_SECRET"] = ("The issuer or client ID changed: enter the client secret for it again, "
                                             "or remove it.")


def oidc_settings_rule(updates, errors):
    """Checks of the single sign-on fields that only make sense together."""
    get = lambda k: updates[k] if k in updates else setting(k)
    if get("AUTH_OIDC_ENABLED") != "1":
        return
    issuer = get("AUTH_OIDC_ISSUER")
    problem = oidc.issuer_problem(issuer)
    if problem and "AUTH_OIDC_ISSUER" not in os.environ:
        errors["AUTH_OIDC_ISSUER"] = problem
    if not get("AUTH_OIDC_CLIENT_ID") and "AUTH_OIDC_CLIENT_ID" not in os.environ:
        errors["AUTH_OIDC_CLIENT_ID"] = "Enter the client ID from your provider."
    if "openid" not in get("AUTH_OIDC_SCOPES").split() and "AUTH_OIDC_SCOPES" not in os.environ:
        errors["AUTH_OIDC_SCOPES"] = "The scopes must include openid."
    if not (get("AUTH_OIDC_ALLOWED_USERS").split() or get("AUTH_OIDC_ALLOWED_GROUPS").split()) \
            and "AUTH_OIDC_ALLOWED_USERS" not in os.environ:
        errors["AUTH_OIDC_ALLOWED_USERS"] = "Name the users (or * for everyone the provider lets in), or set groups below."


def check_setting(s, form, cfg, errors):
    """The value to store for setting s from the submitted form, or None to leave it as it is;
    problems go into errors[key]."""
    key, kind = s["key"], s["kind"]
    if key in ENV_OVERRIDES and key in os.environ:
        return None                             # the environment variable wins; the field is locked
    if key in setting_locks():
        return None
    if kind == "bool":
        return "1" if form.get(key) else "0"
    if kind == "event_groups":
        picked = set(form.getlist(key))
        return " ".join(gr for gr in EVENT_GROUPS if gr in picked) or "none"
    if kind == "secret":
        if form.get(key + "__remove"):
            return ""
        val = form.get(key, "").strip()
        if val and (FORBIDDEN_RE.search(val) or re.search(r"\s", val)):
            errors[key] = 'Not allowed: spaces, " ` \\ and $.'
            return None
        return val or None                      # empty: keep the stored one
    val = form.get(key, "").strip()
    if FORBIDDEN_RE.search(val):
        errors[key] = 'Not allowed: " ` \\ line breaks and $ (except $HOME).'
    elif kind in ("choice", "accent", "style"):
        if val not in dict(s["choices"]):
            errors[key] = "Choose one of the listed values."
    elif kind == "preset":
        if not val:
            errors[key] = "Choose a preset."
        elif val not in dict(preset_choices()):
            errors[key] = "Unknown preset."
    elif kind == "number":
        if not re.fullmatch(r"\d{1,6}", val or "0"):
            errors[key] = "Enter a whole number (0 = off)."
        else:
            val = str(int(val or 0))
    elif key == "ENCODED_DIR" and not val:
        errors[key] = "This folder is required."
    elif key == "RENAME_LANG_MAIN" and not re.fullmatch(r"[A-Za-z]{2,3}", val):
        errors[key] = "Enter a language code of 2 or 3 letters, e.g. ger."
    elif key in ("RENAME_LANG_MULTI", "RENAME_LANG_ONLY", "RENAME_LANG_SUBS") and not re.fullmatch(r"[A-Za-z0-9.-]*", val):
        errors[key] = "Use letters, digits, dots and hyphens only, e.g. german.dl."
    elif key == "RENAME_LANG_TOKENS" and not re.fullmatch(r"[A-Za-z0-9 -]*", val):
        errors[key] = "Use words of letters and digits, separated by spaces."
    return val


def plex_token_rule(updates, errors):
    """A stored token is only kept for the servers it was entered for: a PLEX_URL naming
    another server needs the token again (or no token)."""
    url = updates.get("PLEX_URL")
    if url is None or "PLEX_TOKEN" in updates:
        return
    old_url, old_token = stored_plex()
    if old_token and url and not url_hosts(url) <= url_hosts(old_url):
        errors["PLEX_TOKEN"] = ("The URL names a server this token wasn't entered for. "
                                "Enter the token again, or remove it.")


def about_info():
    """What Settings -> About shows: versions, where things are, how this install runs."""
    here = presets.capabilities()
    worker = None if encodes_here() else presets.worker_capabilities()
    docker = Path("/.dockerenv").exists()
    mode = ("Docker, encodes in the container" if docker and encodes_here() else
            "Docker, web UI and scans only (a native worker encodes)" if docker else "Native")
    try:
        db_size = enc.DB_FILE.stat().st_size
    except OSError:
        db_size = None
    hb = lambda c: (f"{c.get('handbrake') or '?'} on {c.get('platform') or '?'}" if c and c.get("available") else "not found")
    return {
        "mode": mode,
        "handbrake": hb(here), "handbrake_worker": hb(worker) if worker else None,
        "ffprobe": enc.FFPROBE if getattr(enc, "FFPROBE", None) else None,
        "python": sys.version.split()[0],
        "data_dir": enc.DATA_DIR, "config_file": enc.CONFIG_FILE, "db_file": enc.DB_FILE, "db_size": db_size,
        "env": {k: shown_env(k, v) for k, v in os.environ.items()
                if k in ("ENCODING_DATA_DIR", "ENCODING_DB_FILE", "WEB_HOST", "WEB_PORT") or k in ENV_OVERRIDES},
        "shares": len(enc.ROOT_CANDIDATES),
    }


# ─── API tokens (Settings → API) ──────────────────────────────────────────────
_NEW_TOKENS = {}                                # one-time display: nonce -> (token, created)
REAUTH_SECONDS = 600


def reauth_problem(form):
    """Creating a token needs the password (and the two-factor code) again, or a single sign-on
    within the last 10 minutes."""
    if session.get("auth_method") == "oidc":
        if time.time() - session.get("auth_at", 0) <= REAUTH_SECONDS:
            return None
        return "Sign out and sign in again with single sign-on (at most 10 minutes ago) to create a token."
    if throttled():
        return throttled()
    if not auth.check_password(form.get("current", "")):
        auth.failed(client())
        return "The current password is wrong. No token was created."
    if auth.mfa() and not auth.check_mfa(form.get("code", "")):
        auth.failed(client())
        return "The two-factor code is wrong. No token was created."
    auth.succeeded(client())
    return None


def api_done(message, kind="ok"):
    flash(message, kind)
    return redirect(url_for("settings", section="api") + "#tokens")


@app.route("/settings/api/tokens", methods=["POST"])
def api_token_create():
    form = request.form
    problem = reauth_problem(form)
    if problem:
        return api_done(problem, "error")
    allowed, problem = apitokens.parse_allowed(form.get("allowed", ""))
    if problem:
        return api_done(problem, "error")
    try:
        expires = int(form.get("expires", apitokens.DEFAULT_EXPIRY))
        token, rec = apitokens.create(form.get("name", ""), form.getlist("scope"), expires, allowed,
                                      created_by=session.get("auth_user", ""), opt_in=form.get("opt_in") == "1")
    except ValueError as e:
        return api_done(str(e), "error")
    now = time.time()
    for k in [k for k, (_, t) in _NEW_TOKENS.items() if now - t > 300]:
        del _NEW_TOKENS[k]
    nonce = secrets.token_urlsafe(16)
    _NEW_TOKENS[nonce] = (token, now)
    session["api_show"] = nonce
    return api_done(f"Token {rec['name']} created. Copy it now: it isn't shown again.")


@app.route("/settings/api/tokens/<tid>/edit", methods=["POST"])
def api_token_edit(tid):
    allowed, problem = apitokens.parse_allowed(request.form.get("allowed", ""))
    if problem:
        return api_done(problem, "error")
    try:
        ok = apitokens.update(tid, name=request.form.get("name"), allowed=allowed)
    except ValueError as e:
        return api_done(str(e), "error")
    return api_done("Token saved." if ok else "No such token.", "ok" if ok else "error")


@app.route("/settings/api/tokens/<tid>/revoke", methods=["POST"])
def api_token_revoke(tid):
    n = apitokens.revoke(tid)
    return api_done("Token revoked: it no longer works." if n else "No such active token.", "ok" if n else "error")


@app.route("/settings/api/tokens/revoke-all", methods=["POST"])
def api_token_revoke_all():
    n = apitokens.revoke(every=True)
    return api_done(f"{n} token{'s' if n != 1 else ''} revoked.")


def api_context():
    nonce = session.pop("api_show", None)
    shown = _NEW_TOKENS.pop(nonce, (None,))[0] if nonce else None
    base = request.host_url.rstrip("/") + request.script_root + api.bp.url_prefix
    return {"tokens": apitokens.tokens(), "scopes": apitokens.SCOPES, "bundles": apitokens.BUNDLES,
            "opt_in": apitokens.OPT_IN, "expiry": apitokens.EXPIRY_DAYS, "default_expiry": apitokens.DEFAULT_EXPIRY,
            "new_token": shown, "base": base, "routes": api.ROUTES, "oidc_session": session.get("auth_method") == "oidc",
            "mfa": bool(auth.mfa()), "client": client(), "activity": api_activity()}


def api_activity():
    """The Activity panel: the newest API requests, filtered by ?token=, ?failed=1, ?writes=1."""
    args = request.args
    rows = enc.api_log(token_id=args.get("token") or None, failed=args.get("failed") == "1",
                       writes=args.get("writes") == "1", limit=200)
    return {"rows": rows, "token": args.get("token", ""), "failed": args.get("failed") == "1",
            "writes": args.get("writes") == "1"}


def settings_nav():
    """[(sidebar group, [(slug, title)])] in page order."""
    out = []
    for slug, (group, title, _) in SETTINGS_PAGES.items():
        if not out or out[-1][0] != group:
            out.append((group, []))
        out[-1][1].append((slug, title))
    return out


@app.route("/settings")
def settings_index():
    """The first page; on phones only the list of pages (settings.html, .settings-index)."""
    return settings("library", index=True)


@app.route("/settings/<section>", methods=["GET", "POST"])
def settings(section, index=False):
    if section in OLD_SECTIONS:
        return redirect(url_for("settings", section=OLD_SECTIONS[section]), 301)
    if section not in SETTINGS_PAGES:
        abort(404)
    group, title, _ = SETTINGS_PAGES[section]
    panels = page_fields(section)
    cfg = {**SETTING_DEFAULTS, **raw_config(),         # fields set by the environment show its value
           **{k: os.environ[k] for k in ENV_OVERRIDES if k in os.environ and SETTINGS[k]["kind"] != "secret"}}
    errors, files_rows = {}, None
    if request.method == "POST":
        updates = {}
        if section == "pages":
            updates, errors, files_rows = files_settings_form(request.form)
        for _, fields in panels:
            for s in fields:
                val = check_setting(s, request.form, cfg, errors)
                if val is not None:
                    updates[s["key"]] = val
        plex_token_rule(updates, errors)
        if section == "security":
            oidc_secret_rule(updates, errors)
            oidc_settings_rule(updates, errors)
        if not errors:
            enc.write_config(updates)
            flash(f"{title}: saved.", "ok")
            return redirect(url_for("settings", section=section))
        cfg.update({k: v for k, v in updates.items() if v is not None and SETTINGS.get(k, {}).get("kind") != "secret"})

    return render_template(
        "settings.html", section=section, group=group, title=title, panels=panels, cfg=cfg, errors=errors, index=index,
        settings_nav=settings_nav(), accents=ACCENTS,
        example=(EXAMPLE_NAME, enc.suggest_name(EXAMPLE_NAME, "x.mkv", "hevc", "rf20", cfg=cfg)) if section == "replace" else None,
        lang_example=(LANG_EXAMPLE, language_examples(cfg)) if section == "replace" else None,
        checks={s["key"]: path_checks(cfg.get(s["key"]) or "") for _, f in panels for s in f if s["kind"] == "paths"},
        secrets_set={s["key"]: bool(os.environ.get(s["key"]) or (stored_plex()[1] if s["key"] == "PLEX_TOKEN" else stored_oidc()[2]))
                     for _, f in panels for s in f if s["kind"] == "secret"},
        preset_list=preset_choices(), default_preset=presets.name_of(cfg.get("DEFAULT_PRESET", "")),
        date_formats=DATE_FORMATS, event_groups=EVENT_GROUPS,
        shares=share_list(cfg) if section in ("library", "encoding") else [], open_share=request.args.get("open", ""),
        next_share=enc.next_share_number() if section == "library" else None,
        files_settings=files_settings_context(files_rows, request.form if files_rows is not None else None)
        if section == "pages" else None,
        about=about_info() if section == "about" else None,
        security=security_context() if section == "security" else None, locks=setting_locks(),
        api_info=api_context() if section == "api" else None,
        config_file=enc.CONFIG_FILE, config_exists=enc.CONFIG_FILE.exists(),
        env_overrides={k: shown_env(k, os.environ[k]) for k in ENV_OVERRIDES if k in os.environ})


@app.route("/settings/plex/test", methods=["POST"])
def settings_plex_test():
    """Connection test with the values on the form (not saved yet); an empty token field
    uses the stored token, only for the servers it was entered for (token_for())."""
    url = request.form.get("PLEX_URL", "").strip()
    token = "" if request.form.get("PLEX_TOKEN__remove") else token_for(url, request.form.get("PLEX_TOKEN", "").strip())
    if not token and not request.form.get("PLEX_TOKEN", "").strip() and stored_plex()[1] and not request.form.get("PLEX_TOKEN__remove"):
        return {"ok": False, "message": "The URL names a server the stored token wasn't entered for. Enter the token to test."}
    ok, message = plex_status(url, token, request.form.get("PLEX_PATH_MAP", ""))
    return {"ok": ok, "message": message}


@app.route("/settings/oidc/test", methods=["POST"])
def settings_oidc_test():
    """Connection test with the values on the form (not saved yet); an environment variable wins
    over its field, an empty secret field uses the stored secret for the same issuer and client."""
    form = request.form
    val = lambda k: os.environ[k].strip() if k in os.environ else form.get(k, "").strip()
    cfg = {"issuer": val("AUTH_OIDC_ISSUER").rstrip("/"), "client_id": val("AUTH_OIDC_CLIENT_ID"),
           "scopes": val("AUTH_OIDC_SCOPES") or "openid"}
    cfg["client_secret"] = "" if form.get("AUTH_OIDC_CLIENT_SECRET__remove") else \
        oidc_secret_for(cfg["issuer"], cfg["client_id"], form.get("AUTH_OIDC_CLIENT_SECRET", "").strip())
    ok, message = oidc.test(cfg, redirect_uri())
    return {"ok": ok, "message": message}


@app.route("/settings/paths")
def settings_paths():
    """Live check of a folder field: [[path, exists], …] (static/settings.js)."""
    resp = app.response_class(json.dumps(path_checks(request.args.get("value", ""))), mimetype="application/json")
    resp.headers["Cache-Control"] = "no-store"
    return resp


EXAMPLE_NAME = "Northwind.Station.S02E01.1080p.WEB.h264-NTB.mkv"


@app.route("/settings/replace/example")
def settings_replace_example():
    """The name "Replace…" would suggest for an example file with the settings on the form."""
    cfg = {k: request.args.get(k, "") for k in ("RENAME_CODEC_TAGS", "RENAME_GROUP") + LANG_KEYS}
    for k in ("RENAME_QUALITY", "RENAME_LANGUAGES"):
        cfg[k] = "1" if request.args.get(k) else "0"
    return {"before": EXAMPLE_NAME, "after": enc.suggest_name(EXAMPLE_NAME, "x.mkv", "hevc", "rf20", cfg=cfg),
            "languages": language_examples(cfg)}


LANG_KEYS = ("RENAME_LANG_MAIN", "RENAME_LANG_MULTI", "RENAME_LANG_ONLY", "RENAME_LANG_OTHER", "RENAME_LANG_SUBS",
             "RENAME_LANG_TOKENS")
LANG_EXAMPLE = "Northwind.Station.S02E01.GERMAN.DL.1080p.WEB.h264-NTB.mkv"


def language_examples(cfg):
    """[(audio, name)]: what the language tag makes of an example name for some track sets."""
    def tracks(audio, subs=()):
        return {"audio": [{"lang": a, "title": "", "commentary": False} for a in audio], "subs": list(subs), "error": None}
    cases = [("German, English", tracks(["ger", "eng"])), ("German", tracks(["ger"])),
             ("English", tracks(["eng"])), ("Norwegian, German subtitles", tracks(["nor"], ["ger"]))]
    return [(label, enc.suggest_name(LANG_EXAMPLE, "x.mkv", "hevc", "rf20", cfg=dict(cfg, RENAME_LANGUAGES="1"), tracks=t))
            for label, t in cases]


def settings_problems():
    """Keys of config.example.env that no settings page covers, and settings missing from it
    (python3 webui.py --check-settings; the image workflow runs it)."""
    template = set(enc.parse_config(enc.EXAMPLE_CONFIG, expand=False))
    covered = set(SETTINGS) | SPECIAL_KEYS
    return (sorted(k for k in template if k not in covered and not SHARE_KEY_RE.fullmatch(k)),
            sorted(k for k in covered if k not in template))


def set_password_cli(user=None):
    """python3 webui.py --set-password [--user NAME]: asks for the password twice in a terminal, or
    reads one line from stdin when it isn't one (e.g. docker compose exec -T … < file). Also turns
    the password login back on, so it is the one way back in whatever went wrong."""
    import getpass
    acc = auth.account()
    user = (user or (acc or {}).get("user") or "").strip()
    if not user:
        if not sys.stdin.isatty():
            print("There is no account yet: name it with --user NAME.", file=sys.stderr)
            return 2
        user = input("User name: ").strip()
    problem = auth.user_problem(user)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        password = getpass.getpass(f"New password for {user}: ")
        problem = auth.password_problem(password, getpass.getpass("Again: "))
    else:
        password = sys.stdin.readline().rstrip("\r\n")
        problem = auth.password_problem(password)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    auth.set_account(user, password)
    if enc.CONFIG_FILE.exists() and raw_config().get("AUTH_PASSWORD_LOGIN", "1").strip() == "0":
        enc.write_config({"AUTH_PASSWORD_LOGIN": "1"})      # the way back in after a lock-out
        print("Password login was turned off; it is on again.")
    if os.environ.get("AUTH_PASSWORD_LOGIN", "").strip() == "0":
        print("Note: the environment variable AUTH_PASSWORD_LOGIN=0 keeps the password login off once single sign-on "
              "has worked. Remove it (or set it to 1) and restart, e.g. docker compose up -d.", file=sys.stderr)
    if auth.mfa():
        print("Two-factor authentication stays on; python3 webui.py --disable-mfa turns it off.")
    print(f"{'Password set' if acc else 'Account created'} for {user}. "
          f"{'Every device has to sign in again.' if acc else 'Sign in on the web UI.'}")
    return 0


def create_token_cli(args):
    scopes = apitokens.BUNDLES[args.scopes][1] if args.scopes in apitokens.BUNDLES else \
        [s.strip() for s in args.scopes.split(",") if s.strip()]
    unknown = [s for s in scopes if s not in apitokens.SCOPES]
    if unknown:
        print(f"Unknown scopes: {', '.join(unknown)}. Known: {', '.join(apitokens.SCOPES)}", file=sys.stderr)
        return 2
    expires = 0 if args.expires == "never" else int(args.expires) if args.expires.isdigit() else -1
    allowed, problem = apitokens.parse_allowed(args.allow)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    try:
        token, rec = apitokens.create(args.create_token, scopes, expires, allowed, created_by="command line",
                                      opt_in=args.opt_in)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(token)
    print(f"Token {rec['id']} ({rec['name']}): {' '.join(rec['scopes'])}, expires {rec['expires'] or 'never'}. "
          "It isn't shown again.", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser(description="Handlebreaks web UI")
    ap.add_argument("--host", default=os.environ.get("WEB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("WEB_PORT", "7979")))
    ap.add_argument("--check-settings", action="store_true",
                    help="list config.example.env keys without a settings field and settings missing from it, then exit")
    ap.add_argument("--set-password", action="store_true",
                    help="create the account or set a new password (signs out every device), then exit")
    ap.add_argument("--user", help="with --set-password: the user name (default: the current one)")
    ap.add_argument("--disable-mfa", action="store_true",
                    help="turn off two-factor authentication of the password account (lost phone), then exit")
    ap.add_argument("--create-token", metavar="NAME", help="create an API token and print it once, then exit")
    ap.add_argument("--scopes", default="", help="with --create-token: scopes separated by commas, or a bundle "
                    f"({', '.join(apitokens.BUNDLES)})")
    ap.add_argument("--expires", default=str(apitokens.DEFAULT_EXPIRY), help="with --create-token: 30, 90, 365 or never")
    ap.add_argument("--allow", default="", help="with --create-token: allowed addresses or networks, separated by commas")
    ap.add_argument("--opt-in", action="store_true", help="with --create-token: confirm scopes that change files in "
                    f"the library ({', '.join(sorted(apitokens.OPT_IN))})")
    ap.add_argument("--list-tokens", action="store_true", help="list the API tokens, then exit")
    ap.add_argument("--revoke-token", metavar="ID", help="revoke an API token (or all with --revoke-token all), then exit")
    ap.add_argument("--check-api", action="store_true", help="list API routes without scope, summary or example answer, then exit")
    args = ap.parse_args()
    if args.create_token is not None:
        sys.exit(create_token_cli(args))
    if args.list_tokens:
        for t in apitokens.tokens():
            print(f"{t['id']}  {t['state']:8}  {t['name']}  [{' '.join(t['scopes'])}]  expires {t.get('expires') or 'never'}"
                  f"  last used {t.get('last_used') or 'never'}{'  allowed ' + ' '.join(t['allowed']) if t.get('allowed') else ''}")
        sys.exit(0)
    if args.revoke_token:
        n = apitokens.revoke(every=True) if args.revoke_token == "all" else apitokens.revoke(args.revoke_token)
        print(f"{n} token(s) revoked.")
        sys.exit(0 if n else 1)
    if args.check_api:
        found = api.problems()
        print("API routes with problems:", "; ".join(found) or "none")
        sys.exit(1 if found else 0)
    if args.disable_mfa:
        print("Two-factor authentication is off." if auth.disable_mfa() else "Two-factor authentication wasn't on.")
        sys.exit(0)
    if args.set_password:
        sys.exit(set_password_cli(args.user))
    if args.check_settings:
        uncovered, missing = settings_problems()
        print("Keys without a settings field:", ", ".join(uncovered) or "none")
        print("Settings missing from config.example.env:", ", ".join(missing) or "none")
        sys.exit(1 if uncovered or missing else 0)
    print(f"Handlebreaks web UI: http://{args.host}:{args.port}", file=sys.stderr)
    if auth.account() is None:
        announce_setup_code()
    threading.Thread(target=auto_scan_loop, daemon=True).start()
    threading.Thread(target=replace_sync_loop, daemon=True).start()
    threading.Thread(target=originals_purge_loop, daemon=True).start()
    threading.Thread(target=event_loop, daemon=True).start()
    try:
        from waitress import serve
    except ImportError:
        print("waitress is not installed, starting the Flask development server.", file=sys.stderr)
        app.run(host=args.host, port=args.port)
        return
    serve(app, host=args.host, port=args.port, threads=8)


api.init(sys.modules[__name__])

if __name__ == "__main__":
    main()
