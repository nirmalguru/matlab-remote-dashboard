"""
backend.py - everything that talks to the remote MATLAB servers.

How it works
------------
* You can add as many servers as you like (Settings -> Servers). Each one is a
  `Server`: how to reach it (host, user, port, key) plus the MATLAB and job
  options you last used on it in the New job window. One `Remote` object talks
  to one server.
* It uses your normal `ssh` program, so ~/.ssh/config, your keys and your
  ssh-agent all work exactly as they do in the terminal.
* One SSH "master" connection per server is opened and reused (ControlMaster),
  so every refresh of the dashboard is fast (no new login each time).
* Every remote action is a small bash script sent on stdin (`ssh host bash -s`).
  Values typed by you (paths, MATLAB commands, labels) are embedded base64-
  encoded, so spaces, quotes and special characters can never break anything.
* Jobs started from the dashboard live on the server in ~/.mrdash_jobs/<job-id>/
      run.sh            wrapper that starts MATLAB (readable, plain bash)
      stmt              the MATLAB statement, e.g. run('/home/username/sim/main.m');
      workdir mbin flags nice env label batch mode    launch settings
      log               everything MATLAB prints (stdout + stderr); a link to your
                        own file when you chose a log file name (logpath = where)
      logtmpl maxrun onfinish   log name, queue limit, on-finish command
      pid sid pgid      process ids of the wrapper (used for status / kill)
      created start end exit     timestamps (epoch seconds) and exit code
      killed            written when you stop the job from the dashboard
      group glabel      the sweep it belongs to (one id per launch of several jobs)
      ver               the app version that wrote run.sh
      order paused      its place in the queue (Queue -> Move up/down), held back
      codedir code.md5  checksums of the .m files next to the script, taken at launch
                        (names + checksums only, no copy); checked again when a queued job starts
      codechanged       which files changed while it waited (it starts with a warning)
      host              the machine that runs it. Servers that share one home folder
                        (NFS) see each other's job folders; each lists, stops and
                        removes only its own
  and ~/.mrdash_jobs/.notify/ (readable only by you) holds Settings -> Notifications:
      conf.<host>       the settings, tokens and passwords (base64, read as data),
                        one file per machine
      send              sends the "job ended" message; every job's run.sh calls it
  Jobs are started with `setsid nohup` (or inside tmux), so they keep running
  when you close the dashboard, shut your laptop or lose the connection.
* "This PC" (Server.local = True) is a server like the others, except that its
  scripts run with plain `bash` on this computer instead of over SSH. Its jobs live
  in ~/.mrdash_jobs on this PC, and Files opens a local folder (no sftp:// mount).
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import glob
import http.client
import json
import logging
import logging.handlers
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit

APP_NAME = "MATLAB Remote Dashboard"
APP_VERSION = "1.0.1"        # major.minor.patch, the same as the git tag (v1.0.1)
APP_TITLE = APP_NAME         # shown in the window, menu and notifications (no version)
APP_ID = "mrdash"            # command, install, settings, cache and menu names
# The names hold no version: installing a newer version replaces the app and keeps the settings.
_CONFIG_ROOT = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
CONFIG_DIR = os.path.join(_CONFIG_ROOT, APP_ID)
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
    APP_ID,
)
LOG_FILE = os.path.join(CACHE_DIR, "mrdash.log")    # the app's own log (errors, launches, ...)
MARK = "@@MRDASH_BEGIN@@"

# Where new versions are published (GitHub Releases, tags like v1.0.1)
REPO = "nirmalguru/matlab-remote-dashboard"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"

# Program that ssh runs to ask a question (host key yes/no, password) when there
# is no terminal. The GUI sets this to a small wrapper that shows a dialog.
ASKPASS = ""
# Set by Config.load() when the settings file was unreadable (the GUI shows it once).
LOAD_WARNING = ""

log = logging.getLogger("mrdash")


def setup_logging() -> None:
    """Write the app's own log to ~/.cache/mrdash/mrdash.log (rotated, max ~3 MB)."""
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2,
                                                 encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        log.addHandler(h)
    except OSError:
        log.addHandler(logging.NullHandler())


class RemoteError(Exception):
    """Something went wrong on the server (bad path, MATLAB missing, ...)."""


class ConnectionFailed(RemoteError):
    """SSH itself failed (network, VPN, keys, host name, ...)."""


class LogExists(RemoteError):
    """The chosen log file already exists on the server (launch again with overwrite=True)."""

    def __init__(self, path: str):
        super().__init__(f"The log file already exists on the server:\n{path}")
        self.path = path


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def new_id() -> str:
    """A short random id that identifies one server in the settings."""
    return uuid.uuid4().hex[:8]


def short_name(host: str) -> str:
    """'username@node1.example.org' -> 'node1'  (IP addresses are kept whole)."""
    h = (host or "").strip().split("@")[-1]
    if not h or re.fullmatch(r"[\d.]+|\[?[0-9a-fA-F:]+\]?", h):
        return h
    return h.split(".")[0]


def ssh_config_hosts() -> list[str]:
    """Host aliases from ~/.ssh/config (and the files it Includes), without wildcards."""
    seen: set[str] = set()
    out: list[str] = []

    def read(path: str, depth: int = 0) -> None:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return
        for raw in lines:
            parts = raw.strip().replace("=", " ", 1).split()
            if not parts or parts[0].startswith("#"):
                continue
            key = parts[0].lower()
            if key == "include" and depth < 3:
                for pat in parts[1:]:
                    pat = os.path.expanduser(pat)
                    if not os.path.isabs(pat):
                        pat = os.path.join(os.path.expanduser("~/.ssh"), pat)
                    for p in sorted(glob.glob(pat)):
                        read(p, depth + 1)
            elif key == "host":
                for h in parts[1:]:
                    if not any(c in h for c in "*?!") and h not in seen:
                        seen.add(h)
                        out.append(h)

    read(os.path.expanduser("~/.ssh/config"))
    return out


# The MATLAB and job options of the New job window, with their defaults. Each server
# remembers the values last used on it (Apply, or Launch with "Use these as the defaults").
JOB_OPTION_DEFAULTS = {
    "matlab_bin": "matlab",             # "matlab" = whatever is on the server's PATH
    "matlab_flags": "-nodisplay",
    "use_batch": True,                  # -batch (R2019a+); else -r with try/catch
    "nice": 19,                         # 19 = lowest priority, kind to colleagues
    "env_setup": "",                    # shell lines run before MATLAB
    "launch_mode": "tmux",              # "tmux" (attachable) or "detached"
    "log_file": "",                     # e.g. "{script}_{date}.log"; "" = in the job record folder
    "max_running": 0,                   # 0 = no limit; else extra jobs wait in a queue on the server
    "on_finish": "",                    # shell lines run ON THE SERVER when a job ends (e.g. ntfy, mail)
}

# "This PC": the folder that Files opens, and the job options it starts with
# (a laptop: one job at a time, one MATLAB thread each). Changed like any other server's.
LOCAL_NAME = "this PC"
LOCAL_FILES_DIR = "~/Documents/MATLAB"          # MATLAB's own default folder (userpath) on Linux
LOCAL_JOB_OPTIONS = {"matlab_flags": "-nodisplay -singleCompThread", "max_running": 1}

# Keyboard shortcuts of the main window (toolbar: Shortcuts): action id -> default key.
# "" = no key by default (you can give it one). Keys are Qt's portable text, e.g. "Ctrl+N".
SHORTCUT_DEFAULTS = {
    "new_job": "Ctrl+N", "refresh": "F5", "terminal": "Ctrl+T", "filter": "Ctrl+F",
    "remove": "Del", "settings": "Ctrl+,", "shortcuts": "", "help": "F1",
    "stop": "", "run_again": "", "edit_run": "", "watch": "", "download": "", "files": "",
}


def shortcut_keys(saved) -> dict:
    """The key of every shortcut: what you saved in the Shortcuts window, else the default."""
    saved = saved if isinstance(saved, dict) else {}
    return {k: (saved[k] if isinstance(saved.get(k), str) else d) for k, d in SHORTCUT_DEFAULTS.items()}


# Settings -> Notifications: the message a SERVER sends when a job ends (phone, chat, e-mail).
# It is sent by the server itself, so it also arrives while the dashboard is closed.
NOTIFY_SERVICES = [            # (key, name in the window)
    ("none", "Off"),
    ("telegram", "Telegram"),
    ("ntfy", "ntfy"),
    ("pushover", "Pushover"),
    ("webhook", "Discord / Slack / Mattermost (webhook)"),
    ("email", "E-mail (SMTP)"),
    ("custom", "Custom command"),
]
NOTIFY_DEFAULTS = {
    "service": "none",
    "on_finished": True,                # send when a job finishes / fails / is stopped
    "on_failed": True,
    "on_stopped": True,
    "log_lines": 10,                    # a failed job: add the last lines of its log (0 = none)
    "show_folder": True,                # add the job's working folder
    "telegram_token": "", "telegram_chat": "",
    "ntfy_server": "https://ntfy.sh", "ntfy_topic": "", "ntfy_token": "",
    "pushover_user": "", "pushover_token": "",
    "webhook_url": "",
    "smtp_url": "smtps://smtp.gmail.com:465", "smtp_user": "", "smtp_pass": "",
    "mail_from": "", "mail_to": "",
    "custom": "",
}
# what each service needs before it can send (for a clear message in the window)
NOTIFY_REQUIRED = {
    "telegram": ("telegram_token", "telegram_chat"),
    "ntfy": ("ntfy_server", "ntfy_topic"),
    "pushover": ("pushover_user", "pushover_token"),
    "webhook": ("webhook_url",),
    "email": ("smtp_url", "smtp_user", "smtp_pass", "mail_to"),
    "custom": ("custom",),
}


def notify_settings(values: dict | None) -> dict:
    """The notification settings with defaults filled in (unknown or mistyped keys dropped)."""
    out = dict(NOTIFY_DEFAULTS)
    for k, v in (values or {}).items():
        if k in out and type(v) is type(NOTIFY_DEFAULTS[k]):
            out[k] = v
    if out["service"] not in dict(NOTIFY_SERVICES):
        out["service"] = "none"
    out["log_lines"] = max(0, min(50, out["log_lines"]))
    return out


def notify_missing(values: dict | None) -> list[str]:
    """Settings the chosen service still needs ([] = ready to send)."""
    n = notify_settings(values)
    return [k for k in NOTIFY_REQUIRED.get(n["service"], ()) if not n[k].strip()]


def notify_conf(values: dict | None) -> str:
    """The server's <jobs dir>/.notify/conf.<host>: one NAME=<base64> line per setting
    (quote-proof; read by NOTIFY_SEND_SH). It holds tokens and passwords, so the
    server keeps it readable only by you. An incomplete service sends nothing."""
    n = notify_settings(values)
    if notify_missing(n):
        n["service"] = "none"
    lines = ["# MATLAB Remote Dashboard - Settings -> Notifications (values base64-encoded)"]
    for k, v in n.items():
        if isinstance(v, bool):
            v = "1" if v else "0"
        elif isinstance(v, str) and k != "custom":
            v = v.strip()
        lines.append(f"{k.upper()}={_b64(v)}")
    return "\n".join(lines) + "\n"


def telegram_chats(token: str, timeout: float = 15) -> list[tuple[str, str]]:
    """Chats that wrote to the bot recently: [(chat id, name)], the newest last.
    Asked from this PC (not from a server). Raises RemoteError with a readable reason."""
    token = token.strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
        raise RemoteError("That does not look like a bot token (it looks like 123456789:AAH…, "
                          "from @BotFather).")
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates",
                                    timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 404):
            raise RemoteError("Telegram does not know this token. Copy it again from @BotFather "
                              "(/mybots → your bot → API Token).") from None
        raise RemoteError(f"Telegram answered HTTP {exc.code}.") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise RemoteError(f"Could not reach Telegram from this PC: {exc}") from None
    chats: dict[str, str] = {}
    for u in data.get("result", []):
        msg = u.get("message") or u.get("edited_message") or u.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            name = (chat.get("title")
                    or " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
                    or chat.get("username") or "")
            chats.pop(str(chat["id"]), None)       # keep the newest last
            chats[str(chat["id"])] = name
    return list(chats.items())


def _known_settings(cls, data: dict) -> dict:
    """The settings in data that cls has. One of the wrong type (a file edited by hand) is left
    out, so its default is used."""
    default, out = cls(), {}
    for f in dataclasses.fields(cls):
        if f.name not in data:
            continue
        v, kind = data[f.name], type(getattr(default, f.name))
        if kind is int and not isinstance(v, (bool, int)):
            v = _num(v, int)                        # "22" is fine too
        if isinstance(v, kind) and not (kind is int and isinstance(v, bool)):
            out[f.name] = v
    return out


@dataclass
class Server:
    """One remote machine. Nothing personal is built in: every user adds their own.

    Settings -> Servers edits only the connection (name ... enabled). The other
    fields are the New job window's options as last used on this server."""
    name: str = ""                      # shown on the dashboard; empty = short host name
    host: str = ""                      # host name, IP, or an alias from ~/.ssh/config
    user: str = ""                      # empty = from ~/.ssh/config, else your local user name
    port: int = 22
    identity_file: str = ""             # optional, e.g. ~/.ssh/id_ed25519
    enabled: bool = True                # False = keep it in Settings but don't show/poll it
    local: bool = False                 # True = "this PC": runs with bash here, no SSH, no host
    files_dir: str = LOCAL_FILES_DIR    # this PC only: the folder Files opens
    # ---- remembered New job options (see JOB_OPTION_DEFAULTS)
    matlab_bin: str = JOB_OPTION_DEFAULTS["matlab_bin"]
    matlab_flags: str = JOB_OPTION_DEFAULTS["matlab_flags"]
    use_batch: bool = JOB_OPTION_DEFAULTS["use_batch"]
    nice: int = JOB_OPTION_DEFAULTS["nice"]
    env_setup: str = JOB_OPTION_DEFAULTS["env_setup"]
    launch_mode: str = JOB_OPTION_DEFAULTS["launch_mode"]
    log_file: str = JOB_OPTION_DEFAULTS["log_file"]
    max_running: int = JOB_OPTION_DEFAULTS["max_running"]
    on_finish: str = JOB_OPTION_DEFAULTS["on_finish"]
    default_workdir: str = "~"          # the working folder last used on this server
    launch_form: dict = field(default_factory=dict)    # the New job window as saved by Apply ON THIS server
    matlab_found: list = field(default_factory=list)   # [{"path", "release"}] from Detect MATLAB
    # ---- advanced, only in the settings file: where job records live on the server
    jobs_dir: str = "~/.mrdash_jobs"
    id: str = field(default_factory=new_id)

    @classmethod
    def this_pc(cls, **kw) -> "Server":
        """A new "this PC" server, with the job options suited to a laptop."""
        return cls(**{"name": LOCAL_NAME, "local": True, **LOCAL_JOB_OPTIONS, **kw})

    @property
    def label(self) -> str:
        if self.local:
            return self.name.strip() or LOCAL_NAME
        return self.name.strip() or short_name(self.host) or "new server"

    def files_folder(self) -> str:
        """This PC: the folder Files opens (files_dir, else the home folder if it is missing)."""
        p = os.path.expanduser((self.files_dir or "").strip() or "~")
        return p if os.path.isdir(p) else os.path.expanduser("~")

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user.strip() else self.host

    def connection_key(self) -> tuple:
        """Settings that need a new SSH connection when they change."""
        return (self.local, self.host, self.user, int(self.port or 22), self.identity_file, self.jobs_dir)

    def job_options(self) -> dict:
        return {k: getattr(self, k) for k in JOB_OPTION_DEFAULTS}

    def set_job_options(self, **values) -> None:
        for k, v in values.items():
            if k in JOB_OPTION_DEFAULTS:
                setattr(self, k, v)

    def release_of(self, path: str) -> str:
        """MATLAB release of a detected executable, e.g. 'R2024b' ('' if unknown)."""
        return next((m.get("release", "") for m in self.matlab_found
                     if isinstance(m, dict) and m.get("path") == path), "")

    @classmethod
    def from_dict(cls, data: dict) -> "Server":
        srv = cls(**_known_settings(cls, data))
        srv.id = srv.id or new_id()
        return srv


class UpdateCheckFailed(Exception):
    """The update check got no usable answer (offline, nothing published yet, ...)."""


def parse_version(text: str) -> tuple | None:
    """'v2.10.1' or '2.10.1' -> (2, 10, 1); None for anything else (also v2.6.0-beta)."""
    m = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", (text or "").strip(), re.ASCII)
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(version: str) -> bool:
    """Is this version newer than the running app?"""
    new = parse_version(version)
    return bool(new) and new > parse_version(APP_VERSION)


def release_page(version: str) -> str:
    """The web page of one version. Built here, never taken from the answer."""
    return f"{RELEASES_PAGE}/tag/v{version}" if parse_version(version) else RELEASES_PAGE


def latest_version(timeout: float = 10) -> str:
    """The newest version published on GitHub, e.g. '1.0.1'. Only this address is read; nothing
    about you, your servers or your jobs is sent."""
    req = urllib.request.Request(LATEST_URL, headers={"User-Agent": APP_ID,
                                                      "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            tag = json.loads(r.read(2_000_000))["tag_name"]
    except urllib.error.HTTPError as exc:
        raise UpdateCheckFailed("No version has been published yet." if exc.code == 404
                                else f"GitHub answered with error {exc.code}. Try again later.") from None
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
        raise UpdateCheckFailed(f"GitHub could not be reached or gave an unknown answer.\n{exc}") from None
    new = parse_version(str(tag))
    if not new:
        raise UpdateCheckFailed(f"The newest release has an unknown version number: {str(tag)[:40]}")
    return ".".join(map(str, new))


def _backup_settings(saved_by: str) -> None:
    """First start after an update: keep the settings as the previous version left them."""
    try:
        shutil.copyfile(CONFIG_FILE, CONFIG_FILE + ".bak")
        os.chmod(CONFIG_FILE + ".bak", 0o600)
        log.info("settings of version %s copied to %s.bak", saved_by, CONFIG_FILE)
    except OSError as exc:
        log.warning("could not back up the settings: %s", exc)


@dataclass
class Config:
    servers: list = field(default_factory=list)    # list of Server, in dashboard order
    refresh_s: int = 5
    log_tail_kb: int = 128
    notify: bool = True
    terminal_cmd: str = ""              # empty = auto-detect
    files_cmd: str = ""                 # file manager for sftp:// folders; empty = auto-detect
    add_path: bool = False              # New job: addpath(genpath(pwd)) - last used
    unmount_on_exit: bool = True        # unmount the server folders opened with Files when quitting
    check_updates: bool = True          # look on GitHub once a day for a newer version
    recent: list = field(default_factory=list)     # recent launches, each tagged with its server id
    launch_form: dict = field(default_factory=dict)  # the last Apply (any server): New job opens on its server
    remote_notify: dict = field(default_factory=dict)  # Settings -> Notifications (see NOTIFY_DEFAULTS)
    shortcuts: dict = field(default_factory=dict)  # Shortcuts window: id -> key ("" = none); missing = default
    version: int = 1                    # format of this file
    app_version: str = ""               # the app version that saved it

    @classmethod
    def load(cls) -> "Config":
        """Read the settings file; a missing or broken file gives empty settings."""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as exc:     # unreadable: keep a copy, start fresh
            global LOAD_WARNING
            try:
                os.replace(CONFIG_FILE, CONFIG_FILE + ".broken")
                where = f"It was moved to\n{CONFIG_FILE}.broken\nso you can repair it or copy your servers back."
            except OSError:
                where = "It was left where it is."
            LOAD_WARNING = (f"Your settings file could not be read ({exc}), so the dashboard "
                            f"started with empty settings.\n\n{where}")
            log.error("settings file unreadable: %s", exc)
            return cls()
        saved_by = str(data.get("app_version") or "")
        if saved_by and saved_by != APP_VERSION:
            _backup_settings(saved_by)
        cfg = cls(**_known_settings(cls, data))
        cfg.servers = [Server.from_dict(s) for s in cfg.servers if isinstance(s, dict)]
        cfg.version = 1
        return cfg

    def server(self, sid: str) -> Server | None:
        return next((s for s in self.servers if s.id == sid), None)

    def save(self) -> None:
        # readable only by you: it can hold notification tokens and passwords
        self.app_version = APP_VERSION
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = CONFIG_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dataclasses.asdict(self), f, indent=2)
            f.flush()
            os.fsync(f.fileno())                # on the disk before it replaces the old file
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)

    def add_recent(self, entry: dict, keep: int = 15) -> None:
        self.recent = [r for r in self.recent if r != entry]
        self.recent.insert(0, entry)
        del self.recent[keep:]


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def _error_text(f, limit: int = 2000) -> str:
    """What a program wrote to this error file (the end of it, if it is long)."""
    size = f.seek(0, os.SEEK_END)
    f.seek(max(0, size - limit))
    return ("… " if size > limit else "") + f.read().decode(errors="replace").strip()


def _b64(value) -> str:
    return base64.b64encode(str(value).encode("utf-8")).decode("ascii")


def _vars(**values) -> str:
    """Bash lines that define variables from base64 (quote-proof)."""
    return "".join(f"{k}=\"$(__d '{_b64(v)}')\"\n" for k, v in values.items())


def matlab_quote(text: str) -> str:
    """MATLAB char literal: 'it''s' style escaping."""
    return "'" + text.replace("'", "''") + "'"


def _matlab_scan(text: str) -> tuple[list[tuple[str, int, bool]], str]:
    """Every character of MATLAB code with its bracket depth and whether it is in a string:
    [(character, depth, in string)]. A bracket has the depth of the text around it.
    The second value says what is wrong with the brackets or quotes ("" = nothing)."""
    marks, stack, quote, prev, closed, problem = [], [], "", "", "", ""
    for ch in text:
        if quote:
            if ch == "\n":                          # a string cannot go on in the next line
                problem, quote = problem or "a quote is not closed", ""
                marks.append((ch, len(stack), False))
            else:
                marks.append((ch, len(stack), True))
                closed = ch if ch == quote else ""
                quote = "" if closed else quote
            prev = ch
            continue
        # after a name, a number or a bracket, ' means transpose; '' in a string is one quote
        transpose = ch == "'" and closed != "'" and bool(prev) and (prev.isalnum() or prev in "_)]}.'")
        closed = ""
        if ch in "'\"" and not transpose:
            quote = ch
            marks.append((ch, len(stack), True))
        elif ch in "[{(":
            marks.append((ch, len(stack), False))
            stack.append({"[": "]", "{": "}", "(": ")"}[ch])
        elif ch in "]})":
            if stack and stack[-1] == ch:
                stack.pop()
            else:
                problem = problem or f"there is a {ch} too many"
            marks.append((ch, len(stack), False))
        else:
            marks.append((ch, len(stack), False))
        prev = ch
    if quote:
        problem = problem or "a quote is not closed"
    elif stack:
        problem = problem or f"a {stack[-1]} is missing"
    return marks, problem


def _split_top(text: str, separators: str) -> list[str]:
    """Split at these characters, but not inside brackets or strings; empty parts are left out."""
    parts, cur = [], []
    for ch, depth, in_string in _matlab_scan(text)[0]:
        if ch in separators and depth == 0 and not in_string:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def join_command(text: str) -> str:
    """Several lines of MATLAB code as one line: comments are left out (a % would hide everything
    after it), lines ending in ... are continued, the others are separated by ';'."""
    out, go_on, block = "", False, 0
    for line in text.splitlines():
        line = line.strip()
        if line in ("%{", "%}"):                       # a block comment
            block = max(0, block + (1 if line == "%{" else -1))
            continue
        if block:
            continue
        marks = _matlab_scan(line)[0]
        code, more = line, False
        for i, (ch, _depth, in_string) in enumerate(marks):
            if in_string:
                continue
            if ch == "%" or line.startswith("...", i):
                code, more = line[:i].rstrip(), ch != "%"
                break
        if code:
            if out:
                glue = go_on or out.endswith((";", ",", "[", "{", "(")) or code.startswith(("]", "}", ")"))
                out += " " if glue else "; "
            out += code
            go_on = more
        else:
            go_on = go_on or more
    return out


def build_statement(kind: str, script: str = "", command: str = "",
                    add_path: bool = False) -> str:
    """The MATLAB code that the job runs."""
    code = f"run({matlab_quote(script)});" if kind == "script" else join_command(command)
    return f"{_ADDPATH} {code}" if add_path else code


_ADDPATH = "addpath(genpath(pwd));"


@functools.lru_cache(maxsize=4096)
def _sweep_value_text(value: str) -> str:
    """How one value is written in the Sweep field so that it stays one value: 4 -> 4, but
    [1 2] -> {[1 2]}. "" if that is not possible."""
    for text in (value, "{" + value + "}"):
        try:
            if parse_sweep("x = " + text)[1] == [value.strip()]:
                return text
        except ValueError:
            pass
    return ""


@functools.lru_cache(maxsize=4096)
def _assignments(stmt: str) -> tuple:
    s = stmt[len(_ADDPATH):].lstrip() if stmt.startswith(_ADDPATH) else stmt
    out = []
    while (m := re.match(r"([A-Za-z]\w*) = ", s)):
        rest = s[m.end():]
        end = next((i for i, (ch, depth, in_string) in enumerate(_matlab_scan(rest)[0])
                    if ch == ";" and depth == 0 and not in_string), -1)
        if end < 1 or rest[end:end + 2] != "; " or not _sweep_value_text(rest[:end]):
            break
        out.append((m.group(1), rest[:end]))
        s = rest[end + 2:]
    return tuple(out)


def sweep_assignments(stmt: str) -> list[tuple[str, str]]:
    """'BFN = 4; NRB = 50; run(...)' -> [('BFN', '4'), ('NRB', '50')]: the sweep values a job
    was started with (they are set first, after an optional addpath)."""
    return list(_assignments(stmt or ""))


def sweep_from_stmt(stmt: str) -> str:
    """'IBO = 4; run(...)' -> 'IBO = 4'; several variables come one per line."""
    return "\n".join(f"{n} = {_sweep_value_text(v)}" for n, v in sweep_assignments(stmt))


def sweep_prefix(assignments) -> str:
    """[('BFN', '4'), ('NRB', '50')] -> 'BFN = 4; NRB = 50; ' (put before the job's statement)."""
    return "".join(f"{n} = {v}; " for n, v in assignments)


def parse_sweeps(text: str, limit: int = 200) -> list[tuple[str, list[str]]]:
    """Several sweep variables, one per line (or separated by ';'):

        BFN = 1:5
        NRB = [25 50]           ->  [('BFN', ['1', ..., '5']), ('NRB', ['25', '50'])]

    Every combination becomes one job, so the number of jobs is the product of the
    numbers of values (at most `limit`). A variable with one value is simply set."""
    problem = _matlab_scan(text or "")[1]
    if problem:
        raise ValueError("in the sweep, " + problem)
    specs, seen, total = [], set(), 1
    for part in _split_top(text or "", "\n;"):
        name, values = parse_sweep(part, limit)
        if name in seen:
            raise ValueError(f"the sweep sets {name} twice")
        seen.add(name)
        specs.append((name, values))
        total *= len(values)
        if total > limit:
            raise ValueError(f"the sweep gives {total} jobs - at most {limit} at once")
    return specs


def sweep_jobs(specs: list[tuple[str, list[str]]]) -> list[list[tuple[str, str]]]:
    """Every combination of the sweep values, the first variable changing slowest:
    [('BFN', ['1', '2']), ('NRB', ['25', '50'])] -> [[BFN=1, NRB=25], [BFN=1, NRB=50], ...]."""
    if not specs:
        return []
    combos: list[list[tuple[str, str]]] = [[]]
    for name, values in specs:
        combos = [c + [(name, v)] for c in combos for v in values]
    return combos


_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_RANGE = re.compile(rf"({_NUM})\s*:\s*({_NUM})(?:\s*:\s*({_NUM}))?")


def _expand_range(m: re.Match, limit: int) -> list[str]:
    """0:2:6 -> ['0', '2', '4', '6']"""
    a, b, c = (float(x) if x is not None else None for x in m.groups())
    start, step, stop = (a, b, c) if c is not None else (a, 1.0, b)
    if step == 0:
        raise ValueError("the sweep step cannot be 0")
    n = int((stop - start) / step + 1e-9) + 1
    if n < 1:
        raise ValueError("the sweep range is empty")
    if n > limit:
        raise ValueError(f"the sweep has {n} values - at most {limit} jobs at once")
    return [f"{start + i * step:.12g}" for i in range(n)]


def parse_sweep(text: str, limit: int = 200) -> tuple[str, list[str]]:
    """'IBO = [0 2 4 6]'  /  'IBO = 0:2:6'  /  "mod = {'QPSK','16APSK'}"  ->  (name, values).

    As in MATLAB, [1:3 10] is four values and {[1 2], [3 4]} is two (each one a vector).
    Each value is MATLAB source text (strings keep their quotes). Empty text -> ("", [])."""
    text = (text or "").strip().rstrip(";")
    if not text:
        return "", []
    m = re.fullmatch(r"([A-Za-z]\w*)\s*=\s*(.+)", text, re.S)
    if not m:
        raise ValueError("write the sweep as  name = values,  e.g.  EbN0dB = [0 2 4 6]")
    name, body = m.group(1), m.group(2).strip()
    marks, problem = _matlab_scan(body)
    if problem:
        raise ValueError(f"in the sweep of {name}, {problem}")
    cell = False
    if body[0] in "[{" and next(i for i, (ch, depth, in_string) in enumerate(marks)
                                if i and depth == 0 and not in_string and ch in "]}") == len(body) - 1:
        cell = body[0] == "{"
        body = body[1:-1].strip()
    r = None if cell else _RANGE.fullmatch(body)
    if r:
        return name, _expand_range(r, limit)
    values = []
    for part in _split_top(body, ",;\n"):
        for v in [part] if part.startswith("@") else _split_top(part, " \t"):
            if re.match(r"[*/\\^&|<>=:]", v) or re.search(r"[-+*/\\^&|<>=:~]$", v):
                raise ValueError(f"in the sweep of {name}, write a calculation without spaces, e.g. 2*pi")
            r = None if cell else _RANGE.fullmatch(v)
            if r:
                values += _expand_range(r, limit)
            elif not cell and any(ch == ":" and depth == 0 and not q for ch, depth, q in _matlab_scan(v)[0]):
                raise ValueError(f"the range {v} in the sweep of {name} needs numbers, e.g. 1:5")
            else:
                values.append(v)
    if not values:
        raise ValueError("the sweep has no values")
    if len(values) > limit:
        raise ValueError(f"the sweep has {len(values)} values - at most {limit} jobs at once")
    return name, values


def sweep_part(label: str) -> tuple[str, str]:
    """'Psat [BFN=1, simOpt=2]' -> ('Psat', 'BFN=1, simOpt=2'); no [..=..] at the end -> (label, '')."""
    label = label or ""
    depth = 0
    for i in range(len(label) - 1, -1, -1) if label.endswith("]") else ():
        depth += {"]": 1, "[": -1}.get(label[i], 0)
        if depth == 0:                                  # the [ that belongs to the last ]
            inside = label[i + 1:-1]
            return (label[:i].rstrip(), inside) if "=" in inside else (label, "")
    return label, ""


def sweep_groups(jobs: list[dict]) -> dict[str, tuple[str, str]]:
    """job id -> (group id, group name) for the jobs that belong to one sweep of 2+ jobs
    (the group is recorded at launch)."""
    out: dict[str, tuple[str, str]] = {}
    groups: dict[str, list] = {}
    for j in jobs:
        if j.get("group"):
            groups.setdefault(j["group"], []).append(j)
    for gid, members in groups.items():
        if len(members) >= 2:
            name = next((m.get("glabel") for m in members if m.get("glabel")), "") \
                or sweep_part(members[0].get("label", ""))[0] or "sweep"
            for m in members:
                out[m["id"]] = (gid, name)
    return out


def sweep_text(stmts: list[str]) -> str:
    """The Sweep field that starts these jobs again: every variable with all its values,
    in the order they first appear (Edit & run on a sweep)."""
    names, vals = [], {}
    for stmt in stmts:
        for n, v in sweep_assignments(stmt):
            if n not in vals:
                names.append(n)
                vals[n] = []
            if v not in vals[n]:
                vals[n].append(v)
    lines = []
    for n in names:
        v = vals[n]
        if len(v) == 1:
            lines.append(f"{n} = {_sweep_value_text(v[0]) or v[0]}")
        elif all(re.fullmatch(_NUM, x) for x in v):
            lines.append(f"{n} = [{' '.join(v)}]")
        else:
            lines.append(f"{n} = {{{', '.join(v)}}}")
    return "\n".join(lines)


def queue_key(job: dict) -> str:
    """A queued job's place in its server's queue: its "order" file (the launch time to the
    nanosecond, or a place given with Queue -> Move), else its id (oldest first)."""
    return job.get("order") or job["id"]


def queue_reorder(order: list[tuple[str, str]], selected: set, how: str) -> list[tuple[str, str]]:
    """order: [(job id, key)] in queue order. how: "top", "up", "down" or "bottom".

    The selected jobs move as a block. The same keys are handed out again in the new
    order, so a job queued later still comes after all of them. Returns the (id, new key)
    pairs that change."""
    ids = [i for i, _ in order]
    keys = sorted(k for _, k in order)
    new = list(ids)
    if how == "top":
        new = [i for i in ids if i in selected] + [i for i in ids if i not in selected]
    elif how == "bottom":
        new = [i for i in ids if i not in selected] + [i for i in ids if i in selected]
    elif how == "up":
        for x in range(1, len(new)):
            if new[x] in selected and new[x - 1] not in selected:
                new[x - 1], new[x] = new[x], new[x - 1]
    elif how == "down":
        for x in range(len(new) - 2, -1, -1):
            if new[x] in selected and new[x + 1] not in selected:
                new[x], new[x + 1] = new[x + 1], new[x]
    else:
        raise ValueError(f"unknown move: {how}")
    cur = dict(order)
    return [(i, keys[n]) for n, i in enumerate(new) if cur[i] != keys[n]]


def safe_name(text: str, limit: int = 60) -> str:
    """Something usable in a file name: 'MC sweep, IBO=4' -> 'MC_sweep_IBO=4'."""
    s = re.sub(r"[^A-Za-z0-9._=+-]+", "_", (text or "").strip()).strip("._")
    return s[:limit] or "job"


def expand_log_template(tmpl: str, *, script: str = "", label: str = "", value: str = "",
                        server: str = "", sweep: str = "") -> str:
    """Fill in the placeholders the PC knows. {id} and {date} are filled in on the server.
    {value} = the sweep value(s), e.g. 4 or 4_50;  {sweep} = names and values, e.g. BFN=4_NRB=50."""
    if not tmpl.strip():
        return ""
    base = posixpath.splitext(posixpath.basename(script))[0] if script else "command"
    out = tmpl.strip()
    for key, val in (("{script}", base), ("{label}", label or base),
                     ("{value}", value or ""), ("{sweep}", sweep or ""), ("{server}", server)):
        out = out.replace(key, safe_name(val) if val else "")
    return out


def script_from_stmt(stmt: str) -> str:
    m = re.search(r"run\('((?:[^']|'')*)'\)", stmt or "")
    return m.group(1).replace("''", "'") if m else ""


def is_only_script(code: str) -> bool:
    """Is this just run('...') - and not a command that has a run('...') in it?"""
    script = script_from_stmt(code)
    return bool(script) and code.strip().rstrip(";") == build_statement("script", script=script).rstrip(";")


# --------------------------------------------------------------------------
# Reading MATLAB's output: backspaces, warnings, errors
# --------------------------------------------------------------------------
# MATLAB -batch marks what it prints on stderr with backspaces: a warning comes as
# "[\bWarning: ...]\b" and an error as "{\bError ...}\b" - possibly over several lines.
# They become one-character markers first, so that the backspace rule below cannot
# eat them, and are then used to colour and count the messages.
_W_ON, _W_OFF, _E_ON, _E_OFF = "\x01", "\x02", "\x03", "\x04"
_MARKERS = (("[\b", _W_ON), ("]\b", _W_OFF), ("{\b", _E_ON), ("}\b", _E_OFF))
# A backspace deletes the character before it (progress counters). Written as \x08:
# in a regex, \b outside [...] means "word boundary" and would delete real text.
_BACKSPACE = re.compile(r"[^\x08\n\x01-\x04]\x08")
_WARN_LINE = re.compile(r"Warning: ")                       # without the -batch markers (-r mode)
_ERROR_LINE = re.compile(r"Error using |Error: ")           # first line of an error ("Error in" = stack)


def apply_backspaces(text: str) -> str:
    while "\b" in text:
        new = _BACKSPACE.sub("", text)
        if new == text:
            break
        text = new
    return text.replace("\b", "")


def split_log(text: str, state: str = "") -> tuple[list[tuple[str, str]], str]:
    """MATLAB output -> ([(kind, text), ...], state) with the backspaces applied.

    kind: "" normal, "w" a warning, "e" an error, "m" a line written by the dashboard
    ([mrdash] ...). `state` carries an unfinished warning/error over to the next piece."""
    t = text.replace("\r\n", "\n")
    for mark, code in _MARKERS:
        t = t.replace(mark, code)
    t = apply_backspaces(t).replace("\r", "\n")
    segs: list[tuple[str, str]] = []

    def add(kind, piece):
        if not piece:
            return
        if kind == "":                      # no markers: recognise the usual lines
            for line in piece.splitlines(keepends=True):
                k = ("m" if line.startswith("[mrdash]") else "w" if _WARN_LINE.match(line)
                     else "e" if _ERROR_LINE.match(line) else "")
                if segs and segs[-1][0] == k:
                    segs[-1] = (k, segs[-1][1] + line)
                else:
                    segs.append((k, line))
        elif segs and segs[-1][0] == kind:
            segs[-1] = (kind, segs[-1][1] + piece)
        else:
            segs.append((kind, piece))

    for piece in re.split(r"([\x01-\x04])", t):
        if piece == _W_ON:
            state = state or "w"
        elif piece == _E_ON:
            state = "e"
        elif piece == _W_OFF:
            state = "" if state == "w" else state
        elif piece == _E_OFF:
            state = "" if state == "e" else state
        else:
            add(state, piece)
    return segs, state


def clean_text(text: str) -> str:
    """MATLAB output as plain text: backspaces applied, warning/error markers removed."""
    return "".join(piece for _, piece in split_log(text)[0])


class LogScanner:
    """Reads a job's log piece by piece and counts its MATLAB warnings and errors
    (the Issues column of the job list and the ⚠ / ✖ buttons above the log)."""

    def __init__(self):
        self.warnings = self.errors = 0
        self._carry = ""

    def feed(self, data: bytes) -> None:
        text = self._carry + data.decode("utf-8", errors="replace")
        cut = max(text.rfind("\n"), text.rfind("\r"))
        if cut < 0 and len(text) < 65536:          # wait for the end of the line
            self._carry = text
            return
        if cut < 0:
            cut = len(text) - 1
        self._carry, text = text[cut + 1:], text[:cut + 1]
        self._scan(text)

    def flush(self) -> None:
        """The job has ended: count its last line too, even without a line break."""
        if self._carry:
            text, self._carry = self._carry, ""
            self._scan(text)

    def _scan(self, raw: str) -> None:
        # one error = one "{\b" block; lines starting "Error using" count only without markers
        self.errors += raw.count("{\b")
        for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if _ERROR_LINE.match(line):
                self.errors += 1
            if "\b" in line:
                for mark, _ in _MARKERS:
                    line = line.replace(mark, "")
                line = apply_backspaces(line)
            if _WARN_LINE.match(line):         # -batch marks a warning twice (message, stack)
                self.warnings += 1


def shell_path(path: str) -> str:
    """Quote a remote path for the remote shell, keeping ~ working."""
    path = path.strip() or "~"
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


GENERIC_SSH_HINT = "SSH connection failed."


def explain_ssh_error(msg: str, target: str, host: str = "", port: int = 22) -> str:
    m = msg.strip()
    low = m.lower()
    host = host or target.split("@")[-1]
    known = f"[{host}]:{port}" if port and int(port) != 22 else host
    if "remote host identification has changed" in low:
        hint = ("WARNING: the server's identity (host key) has CHANGED since you last connected. "
                "This happens when a server is reinstalled - but it can also mean someone is "
                "intercepting the connection. Ask your server admin whether the server was "
                "reinstalled. Only if it was, forget the old key with\n\n"
                f"    ssh-keygen -R {known}\n\n"
                "and then press Test connection in Settings → Servers to review the new key.")
    elif "host key verification failed" in low:
        hint = ("The server's identity (host key) is not trusted yet. Open Settings → Servers, "
                "select this server and press Test connection: you will be shown the key "
                "and asked whether to trust it.")
    elif "permission denied" in low:
        hint = ("SSH refused the login. The dashboard logs in with an SSH key, without a "
                "password: open Settings → Servers and press Set up key login (once), "
                f"or run  ssh-copy-id {target}  in a terminal. If your key has a passphrase, "
                "make sure it is loaded (ssh-add).")
    elif "could not resolve" in low or "name or service not known" in low:
        hint = "Host name not found. Check the host in Settings → Servers, or connect to your VPN."
    elif any(s in low for s in ("timed out", "no route", "unreachable", "connection refused")):
        hint = "Server not reachable. Are you on the right network / VPN?"
    else:
        hint = GENERIC_SSH_HINT
    return f"{hint}\n\nssh said: {m}" if m else hint


@functools.lru_cache(maxsize=1)
def ssh_version() -> tuple[int, int]:
    """(major, minor) of the local OpenSSH client, (0, 0) if unknown."""
    try:
        p = subprocess.run(["ssh", "-V"], capture_output=True, timeout=5)
        m = re.search(rb"OpenSSH_(\d+)\.(\d+)", p.stderr + p.stdout)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    except (OSError, subprocess.SubprocessError):
        return (0, 0)


def find_public_key(identity_file: str = "") -> str:
    """Path of the public key to install on a server ('' if there is none yet)."""
    if identity_file.strip():
        p = os.path.expanduser(identity_file.strip()) + ".pub"
        return p if os.path.isfile(p) else ""
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        p = os.path.expanduser(f"~/.ssh/{name}.pub")
        if os.path.isfile(p):
            return p
    return ""


def create_key() -> str:
    """Create ~/.ssh/id_ed25519 (no passphrase) and return the .pub path."""
    path = os.path.expanduser("~/.ssh/id_ed25519")
    if os.path.exists(path):
        raise RemoteError(f"{path} already exists")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    p = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path,
                        "-C", f"{os.environ.get('USER', 'me')}@{os.uname().nodename} (MATLAB Remote Dashboard)"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if p.returncode != 0:
        raise RemoteError("ssh-keygen failed: " + p.stderr.decode(errors="replace").strip())
    log.info("created SSH key %s", path)
    return path + ".pub"


# --------------------------------------------------------------------------
# Server folders in your file manager (Files / Nautilus mount them with GVfs)
# --------------------------------------------------------------------------
def sftp_root(srv: Server) -> str:
    """sftp://[user@]host[:port]/ - the address the file manager opens and mounts."""
    host = srv.host.strip()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"                                  # IPv6 address
    user = f"{quote(srv.user.strip(), safe='')}@" if srv.user.strip() else ""
    port = f":{int(srv.port)}" if int(srv.port or 22) != 22 else ""
    return f"sftp://{user}{host}{port}/"


def sftp_url(srv: Server, path: str) -> str:
    """sftp:// address of a folder on the server, e.g. sftp://username@node1/home/username/sim."""
    path = path if path.startswith("/") else "/" + path
    return sftp_root(srv).rstrip("/") + quote(path)


def _split_sftp(uri: str) -> tuple[str, str, int] | None:
    """'sftp://username@Node1:2222/x' -> ('username', 'node1', 2222); None if it is not sftp://."""
    try:
        u = urlsplit(uri.strip())
        if u.scheme != "sftp" or not u.hostname:
            return None
        return unquote(u.username or ""), u.hostname.lower(), u.port or 22
    except ValueError:
        return None


def parse_gio_mounts(text: str) -> list[str]:
    """The sftp:// locations in the output of `gio mount -l`, e.g.
    'Mount(0): username on node1 -> sftp://username@node1/'  ->  ['sftp://username@node1/']"""
    out: list[str] = []
    for line in text.splitlines():
        m = re.match(r"\s*Mount\(\d+\):.*->\s*(sftp://\S+)\s*$", line)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def find_mount(root: str, mounts: list[str]) -> str:
    """The mount in `mounts` for the sftp:// address `root` ('' if none)."""
    want = _split_sftp(root)
    if not want:
        return ""
    for uri in mounts:
        got = _split_sftp(uri)
        # same host and port; the user must match when both name one
        if got and got[1:] == want[1:] and (not want[0] or not got[0] or got[0] == want[0]):
            return uri
    return ""


def mount_of(srv: Server, mounts: list[str]) -> str:
    """The mount in `mounts` that shows this server ('' if none)."""
    return find_mount(sftp_root(srv), mounts) if srv.host.strip() and not srv.local else ""


def sftp_mounts() -> list[str]:
    """The sftp:// folders mounted right now by GVfs (Files, Nemo, Caja, ...); [] without GVfs."""
    if not shutil.which("gio"):
        return []
    try:
        p = subprocess.run(["gio", "mount", "-l"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_gio_mounts(p.stdout.decode(errors="replace"))


def unmount(uri: str, wait: bool = True) -> None:
    """Unmount a server folder, like the eject button in Files. Open files are not forced closed.

    wait=False starts `gio mount -u` and returns at once (used when the app quits)."""
    cmd = ["gio", "mount", "-u", uri]
    if not shutil.which("gio"):
        raise RemoteError("The 'gio' program is missing, so the folder cannot be unmounted from here.")
    if not wait:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        log.info("unmounting %s", uri)
        return
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RemoteError(f"Unmounting {uri} took too long.")
    if p.returncode != 0:
        msg = p.stderr.decode(errors="replace").strip()
        raise RemoteError(msg or f"gio mount -u {uri} failed (exit {p.returncode})")
    log.info("unmounted %s", uri)


# --------------------------------------------------------------------------
# Remote bash scripts
# --------------------------------------------------------------------------
PRELUDE = r'''
__d() { printf '%s' "$1" | base64 -d; }
__home() { case "$1" in "~") printf '%s' "$HOME";; "~/"*) printf '%s/%s' "$HOME" "${1:2}";; *) printf '%s' "$1";; esac; }
echo "@@MRDASH_BEGIN@@"
'''

# run.sh - written into every job folder; this is what actually runs MATLAB.
RUNNER_SH = r'''#!/bin/bash
# Generated by MATLAB Remote Dashboard - runs one MATLAB job.
D="$(cd "$(dirname "$0")" && pwd)"
echo $$ > "$D/pid"
ps -o sid= -p $$ | tr -d ' ' > "$D/sid"
ps -o pgid= -p $$ | tr -d ' ' > "$D/pgid"
WD="$(cat "$D/workdir")"
T0=""
# when the job ends, here on the server: the job's own on-finish command (New job ->
# "When it ends, run"), then the message of Settings -> Notifications (../.notify/send)
hook() {
  [ ! -f "$D/hookdone" ] || return 0
  : > "$D/hookdone"
  local N; N="$(dirname "$D")/.notify/send"
  [ -s "$D/onfinish" ] || [ -x "$N" ] || return 0
  local st=failed lbl rt=0
  # "killed" is written by Stop; the same exit code without it (e.g. out of memory) is a failure
  if [ -f "$D/killed" ]; then st=stopped; elif [ "$1" = 0 ]; then st=finished; fi
  lbl="$(cat "$D/label" 2>/dev/null)"; [ -n "$lbl" ] || lbl="${D##*/}"
  [ -n "$T0" ] && rt=$(( $(date +%s) - T0 ))
  (
    export MRDASH_ID="${D##*/}" MRDASH_STATUS="$st" MRDASH_EXIT="$1" MRDASH_LABEL="$lbl" MRDASH_HOST="$(hostname)" \
      MRDASH_FOLDER="$WD" MRDASH_LOG="$(readlink -f "$D/log")" MRDASH_RUNTIME="$rt" \
      MRDASH_MESSAGE="MATLAB job \"$lbl\" $st on $(hostname) (exit $1, $((rt / 3600))h $((rt % 3600 / 60))m)"
    if [ -s "$D/onfinish" ]; then
      echo "[mrdash] running the on-finish command"
      timeout 120 bash "$D/onfinish" < /dev/null 2>&1 | sed 's/^/[mrdash] on-finish: /'
    fi
    if [ -x "$N" ]; then
      timeout 60 "$N" < /dev/null 2>&1 | sed 's/^/[mrdash] notification: /'
    fi
  )
}
finish() {
  rm -f "$D/queued"
  [ -f "$D/exit" ] || echo "$1" > "$D/exit"
  [ -f "$D/end" ] || date +%s > "$D/end"
  hook "$1"
}
trap 'echo "[mrdash] stopped (SIGTERM)"; finish 143; exit 143' TERM
trap 'finish 130; exit 130' INT
# queue: wait until fewer than MAXRUN of my other dashboard jobs run on this server.
# Order: each job's "order" file (Queue -> Move up / down), else its id = oldest first.
# While it waits, the dashboard can change "maxrun" and pause it ("paused" file).
qmax() { MAXRUN="$(cat "$D/maxrun" 2>/dev/null)"; case "$MAXRUN" in ''|*[!0-9]*) MAXRUN=0;; esac; }
okey() { OK=""; [ -s "$1/order" ] && IFS= read -r OK < "$1/order"; [ -n "$OK" ] || OK="${1##*/}"; }
before() { local LC_ALL=C; [[ "$1" < "$2" ]]; }
qmax
if [ "$MAXRUN" -gt 0 ]; then
  J="$(dirname "$D")"; said=""; lastmax=""; waspaused=""
  alive() { local p; p="$(cat "$1/pid" 2>/dev/null)"; [ -n "$p" ] &&
            tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -qF "$1/run.sh"; }
  while :; do
    if [ -e "$D/paused" ]; then
      [ -n "$waspaused" ] || echo "[mrdash] paused - it waits until you resume it (Queue -> Resume)"
      waspaused=1
      sleep "${MRDASH_QUEUE_POLL:-10}"; continue
    fi
    [ -z "$waspaused" ] || { echo "[mrdash] resumed"; waspaused=""; said=""; }
    qmax
    if [ "$MAXRUN" -le 0 ]; then rm -f "$D/queued"; echo "[mrdash] no limit any more"; break; fi
    okey "$D"; MYK="$OK"
    n=0; ahead=0
    exec 9>>"$J/.queue.lock"; flock 9 2>/dev/null
    for o in "$J"/*/; do
      o="${o%/}"; [ "$o" = "$D" ] && continue
      [ -f "$o/exit" ] && continue
      alive "$o" || continue
      if [ -f "$o/queued" ]; then
        [ -e "$o/paused" ] && continue              # a paused job lets the others pass
        okey "$o"; before "$OK" "$MYK" && ahead=$((ahead + 1))
      else n=$((n + 1)); fi
    done
    if [ "$n" -lt "$MAXRUN" ] && [ "$ahead" -eq 0 ]; then rm -f "$D/queued"; exec 9>&-; break; fi
    exec 9>&-
    if [ -z "$said" ] || [ "$MAXRUN" != "$lastmax" ]; then
      echo "[mrdash] queued: $n job(s) running (limit $MAXRUN), $ahead waiting before this one"
    fi
    said=1; lastmax="$MAXRUN"
    sleep "${MRDASH_QUEUE_POLL:-10}"
  done
  [ -z "$said" ] || echo "[mrdash] a slot is free - starting"
fi
# the checksums taken at launch: warn if a .m file was edited while this job waited
CDIR="$(cat "$D/codedir" 2>/dev/null)"
if [ -s "$D/code.md5" ] && [ -d "$CDIR" ]; then
  CHG="$(cd "$CDIR" && LC_ALL=C md5sum -c --quiet -- "$D/code.md5" 2>/dev/null | sed -n 's/: FAILED.*$//p' | sed 's|^\./||')"
  if [ -n "$CHG" ]; then
    printf '%s\n' "$CHG" > "$D/codechanged"
    echo "Warning: the code changed after this job was queued: $(printf '%s' "$CHG" | tr '\n' ' ')"
  fi
fi
T0="$(date +%s)"; echo "$T0" > "$D/start"
MBIN="$(cat "$D/mbin")"
FLAGS="$(cat "$D/flags" 2>/dev/null)"
NICE="$(cat "$D/nice" 2>/dev/null)"; [ -n "$NICE" ] || NICE=0
STMT="$(cat "$D/stmt")"
cd "$WD" || { echo "[mrdash] cannot enter folder $WD"; finish 126; exit 126; }
if [ -s "$D/env" ]; then . "$D/env"; fi
echo "[mrdash] host:    $(hostname)"
echo "[mrdash] folder:  $PWD"
[ -s "$D/logpath" ] && echo "[mrdash] log:     $(cat "$D/logpath")"
echo "[mrdash] started: $(date '+%Y-%m-%d %H:%M:%S')"
if [ "$(cat "$D/batch" 2>/dev/null)" = 0 ]; then
  set -- -nosplash -nodesktop -r "try, $STMT, catch ME__mrdash, disp(getReport(ME__mrdash)), exit(1), end, exit(0)"
else
  set -- -batch "$STMT"
fi
echo "[mrdash] command: nice -n $NICE $MBIN $FLAGS $*"
echo "------------------------------------------------------------"
nice -n "$NICE" "$MBIN" $FLAGS "$@" < /dev/null &
wait $!
RC=$?
echo "------------------------------------------------------------"
echo "[mrdash] finished: $(date '+%Y-%m-%d %H:%M:%S')   exit code: $RC"
finish $RC
exit $RC
'''

TMUX_SH = r'''#!/bin/bash
# Generated by MATLAB Remote Dashboard - tmux pane: run the job and show its output.
D="$(cd "$(dirname "$0")" && pwd)"
bash "$D/run.sh" 2>&1 | tee -a "$D/log"
'''

# <jobs dir>/.notify/send - the message of Settings -> Notifications, sent by the server.
# Every job's run.sh calls it when the job ends (MRDASH_STATUS, MRDASH_MESSAGE, ... set);
# MRDASH_STATUS=test sends a test message. Tokens and passwords stay out of every
# command line (other users can see those with ps): curl reads them from a temporary
# config file that only you can read. ./conf.<host> is read as data, never executed.
NOTIFY_SEND_SH = r'''#!/bin/bash
# Generated by MATLAB Remote Dashboard (Settings -> Notifications) - do not edit:
# the dashboard rewrites this file. Your settings are in ./conf.<host> (readable only by you).
N="$(cd "$(dirname "$0")" && pwd)"
# this machine's settings (a home folder shared by several servers holds one conf.<host>
# per server)
CONF="$MRDASH_NOTIFY_CONF"
[ -n "$CONF" ] || CONF="$N/conf.$(hostname)"
[ -r "$CONF" ] || exit 0
while IFS= read -r line || [ -n "$line" ]; do   # NAME=<base64>, split at the first "="
  k="${line%%=*}"; v="${line#*=}"
  case "$k" in ''|*[!A-Z0-9_]*) continue;; esac
  printf -v "C_$k" '%s' "$(printf '%s' "$v" | base64 -d 2>/dev/null)"
done < "$CONF"
SVC="$C_SERVICE"
case "$SVC" in ''|none) exit 0;; esac
ST="${MRDASH_STATUS:-test}"
HOST="${MRDASH_HOST:-$(hostname)}"
case "$ST" in
  finished) [ "$C_ON_FINISHED" = 1 ] || exit 0; ICON="✅";;
  failed)   [ "$C_ON_FAILED" = 1 ] || exit 0; ICON="❌";;
  stopped)  [ "$C_ON_STOPPED" = 1 ] || exit 0; ICON="⏹";;
  *)        ST=test; ICON="🔔";;
esac
if [ "$ST" = test ]; then
  TITLE="MATLAB Remote Dashboard test from $HOST"
  TEXT="$ICON Test message from $HOST: notifications work."
else
  TITLE="MATLAB job $ST on $HOST"
  TEXT="$ICON ${MRDASH_MESSAGE:-MATLAB job $ST on $HOST}"
  if [ "$C_SHOW_FOLDER" = 1 ] && [ -n "$MRDASH_FOLDER" ]; then TEXT+=$'\n'"Folder: $MRDASH_FOLDER"; fi
  NL="$C_LOG_LINES"; case "$NL" in ''|*[!0-9]*) NL=0;; esac
  if [ "$ST" = failed ] && [ "$NL" -gt 0 ] && [ -r "$MRDASH_LOG" ]; then
    T="$(tail -n $((NL + 60)) -- "$MRDASH_LOG" 2>/dev/null | tr -d '\r' |
         grep -v -e '^\[mrdash\]' -e '^-\{20,\}$' -e '^[[:space:]]*$' | tail -n "$NL" | cut -c1-300)"
    [ -n "$T" ] && TEXT+=$'\n\n'"Last lines of the log:"$'\n'"$T"
  fi
fi
TEXT="$(printf '%s' "$TEXT" | tr -d '\000-\010\013-\037\177')"   # no control characters
cut_text() {   # at most $1 bytes, still valid UTF-8
  [ "$(printf '%s' "$TEXT" | wc -c)" -gt "$1" ] || return 0
  local t; t="$(printf '%s' "$TEXT" | head -c "$1")"
  command -v iconv >/dev/null 2>&1 && t="$(printf '%s' "$t" | iconv -c -f UTF-8 -t UTF-8 2>/dev/null)"
  TEXT="$t"$'\n'"[...]"
}
if [ "$SVC" = custom ]; then
  export MRDASH_TEXT="$TEXT" MRDASH_TITLE="$TITLE" MRDASH_STATUS="$ST"
  bash -c "$C_CUSTOM" < /dev/null
  RC=$?
  if [ "$RC" = 0 ]; then echo "sent (custom command)"; else echo "the custom command failed (exit $RC)"; fi
  exit "$RC"
fi
command -v curl >/dev/null 2>&1 || { echo "cannot send: curl is not installed on $HOST"; exit 1; }
CF="$(umask 077; mktemp "$N/.curl.XXXXXX")" || { echo "cannot create a temporary file in $N"; exit 1; }
trap 'rm -f "$CF" "$CF.out" "$CF.err" "$CF.mail"' EXIT
q() {   # a quoted curl config value
  local s="$1"
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; s="${s//$'\n'/\\n}"; s="${s//$'\t'/\\t}"; s="${s//$'\r'/\\r}"
  printf '"%s"' "$s"
}
json() {   # a JSON string
  local s="$1"
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; s="${s//$'\n'/\\n}"; s="${s//$'\t'/\\t}"; s="${s//$'\r'/\\r}"
  printf '"%s"' "$s"
}
opt() { printf '%s = %s\n' "$1" "$(q "$2")" >> "$CF"; }
addr() { local a="$1"; case "$a" in *"<"*">"*) a="${a##*<}"; a="${a%%>*}";; esac; printf '%s' "${a// /}"; }
printf 'silent\nshow-error\n' > "$CF"
opt max-time 30
opt output "$CF.out"
opt write-out '%{response_code}'
case "$SVC" in
  telegram)
    NAME=Telegram; cut_text 3800
    opt url "https://api.telegram.org/bot$C_TELEGRAM_TOKEN/sendMessage"
    opt data-urlencode "chat_id=$C_TELEGRAM_CHAT"
    opt data-urlencode "text=$TEXT"
    opt data-urlencode "disable_web_page_preview=true";;
  ntfy)
    NAME=ntfy; cut_text 3900
    opt url "${C_NTFY_SERVER%/}/$C_NTFY_TOPIC"
    opt header "Title: $TITLE"
    [ "$ST" = failed ] && opt header "Priority: high"
    [ -n "$C_NTFY_TOKEN" ] && opt header "Authorization: Bearer $C_NTFY_TOKEN"
    opt data-raw "$TEXT";;
  pushover)
    NAME=Pushover; cut_text 1000
    opt url "https://api.pushover.net/1/messages.json"
    opt data-urlencode "token=$C_PUSHOVER_TOKEN"
    opt data-urlencode "user=$C_PUSHOVER_USER"
    opt data-urlencode "title=$TITLE"
    opt data-urlencode "message=$TEXT";;
  webhook)
    NAME=webhook; cut_text 1900
    opt url "$C_WEBHOOK_URL"
    opt header "Content-Type: application/json"
    opt data-raw "{\"content\": $(json "$TEXT"), \"text\": $(json "$TEXT")}";;
  email)
    NAME=e-mail
    FROM="${C_MAIL_FROM:-$C_SMTP_USER}"
    {
      printf 'From: %s\r\nTo: %s\r\nSubject: %s\r\nDate: %s\r\n' "$FROM" "$C_MAIL_TO" "$TITLE" "$(LC_ALL=C date -R)"
      printf 'MIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\n'
      printf '%s\r\n' "${TEXT//$'\n'/$'\r\n'}"
    } > "$CF.mail"
    opt url "$C_SMTP_URL"
    case "$C_SMTP_URL" in smtp://*) printf 'ssl-reqd\n' >> "$CF";; esac
    opt user "$C_SMTP_USER:$C_SMTP_PASS"
    opt mail-from "$(addr "$FROM")"
    IFS=',' read -r -a RCPT <<< "$C_MAIL_TO"
    for r in "${RCPT[@]}"; do r="$(addr "$r")"; [ -n "$r" ] && opt mail-rcpt "$r"; done
    opt upload-file "$CF.mail";;
  *) echo "unknown notification service: $SVC"; exit 1;;
esac
CODE="$(curl -K "$CF" 2>"$CF.err")"; RC=$?
if [ "$RC" = 0 ] && [ "${CODE:0:1}" = 2 ]; then echo "sent via $NAME"; exit 0; fi
echo "could not send via $NAME (curl exit $RC, answer ${CODE:-none})"
[ -s "$CF.err" ] && head -c 300 "$CF.err" | tr '\n' ' ' && echo
[ -s "$CF.out" ] && head -c 300 "$CF.out" | tr '\n' ' ' && echo
exit 1
'''

# Writes <jobs dir>/.notify/send and (unless $1 = send-only) .notify/conf.<host>, readable
# only by you (one conf per machine: servers may share the home folder). Prints "NOTIFY<tab>ok" or
# "NOTIFY<tab><reason>". Needs NJ, NCONF.
NOTIFY_FN = r'''
mrdash_notify_sync() {
  local J N C
  J="$(__home "$NJ")"; J="${J%/}"; N="$J/.notify"; C="$N/conf.$(hostname)"
  if ! ( umask 077; mkdir -p "$N" ) 2>/dev/null; then echo "NOTIFY	cannot create $N"; return 1; fi
  chmod 700 "$N" 2>/dev/null
  if ! ( umask 077
         if [ "$1" != send-only ]; then
           printf '%s\n' "$NCONF" > "$C.tmp" && chmod 600 "$C.tmp" && mv -f "$C.tmp" "$C" || exit 1
         fi
         cat > "$N/send.tmp" <<'MRDASH_NOTIFY_EOF' && chmod 700 "$N/send.tmp" && mv -f "$N/send.tmp" "$N/send"
@@SEND@@MRDASH_NOTIFY_EOF
       ) 2>/dev/null; then
    echo "NOTIFY	cannot write in $N"; return 1
  fi
  echo "NOTIFY	ok"
}
'''.replace("@@SEND@@", NOTIFY_SEND_SH)

NOTIFY_SYNC_SH = NOTIFY_FN + r'''
R="$(mrdash_notify_sync)"
case "$R" in "NOTIFY	ok") echo "$R"; exit 0;; *) echo "ERR: ${R#NOTIFY	}"; exit 2;; esac
'''

# A test message with the settings in NCONF (the window's, maybe not saved yet): they
# go to a temporary file, so the saved .notify/conf is not changed.
NOTIFY_TEST_SH = NOTIFY_FN + r'''
R="$(mrdash_notify_sync send-only)"
[ "$R" = "NOTIFY	ok" ] || { echo "ERR: ${R#NOTIFY	}"; exit 2; }
J="$(__home "$NJ")"; J="${J%/}"; N="$J/.notify"
T="$(umask 077; mktemp "$N/.test.XXXXXX")" || { echo "ERR: cannot create a temporary file in $N"; exit 2; }
printf '%s\n' "$NCONF" > "$T"
OUT="$(MRDASH_STATUS=test MRDASH_NOTIFY_CONF="$T" timeout 60 "$N/send" < /dev/null 2>&1)"; RC=$?
rm -f "$T"
printf 'RC\t%s\n' "$RC"
printf '%s\n' "$OUT" | sed 's/^/OUT\t/'
exit 0
'''

LAUNCH_SH = r'''
J="$(__home "$J")"; J="${J%/}"
case "$CLONE" in */*|.*) echo "ERR: bad job id"; exit 2;; esac
mkdir -p "$J" || { echo "ERR: cannot create $J"; exit 3; }
# a new id (another server sharing this home folder may start a job in the same second)
for i in 1 2 3 4 5; do
  ID="$(date +%Y%m%d-%H%M%S)-$(printf '%04x' "$RANDOM")"
  D="$J/$ID"
  mkdir "$D" 2>/dev/null && break
  [ "$i" = 5 ] && { echo "ERR: cannot create $D"; exit 3; }
done
# the machine that runs the job: servers that share this home folder (NFS) see the same
# job folders, and each one lists, stops and removes only its own jobs
hostname > "$D/host"
if [ -n "$CLONE" ]; then
  S="$J/$CLONE"
  [ -f "$S/stmt" ] || { rm -rf "$D"; echo "ERR: job $CLONE not found on the server"; exit 2; }
  for f in stmt workdir mbin flags nice env label batch logtmpl maxrun onfinish group glabel codedir; do
    [ -f "$S/$f" ] && cp "$S/$f" "$D/$f"
  done
else
  __home "$WD" > "$D/workdir"
  printf '%s' "$STMT" > "$D/stmt"
  __home "$MBIN" > "$D/mbin"
  printf '%s' "$FLAGS" > "$D/flags"
  printf '%s' "$NICE" > "$D/nice"
  printf '%s\n' "$ENVSETUP" > "$D/env"
  printf '%s' "$LABEL" > "$D/label"
  printf '%s' "$BATCH" > "$D/batch"
  printf '%s' "$LOGT" > "$D/logtmpl"
  printf '%s' "$MAXRUN" > "$D/maxrun"
  [ -n "$ONFINISH" ] && printf '%s\n' "$ONFINISH" > "$D/onfinish"
  [ -n "$GROUP" ] && printf '%s' "$GROUP" > "$D/group"
  [ -n "$GLABEL" ] && printf '%s' "$GLABEL" > "$D/glabel"
  [ -n "$CODEDIR" ] && __home "$CODEDIR" > "$D/codedir"
fi
printf '%s' "$VER" > "$D/ver"
# its place in the queue: the launch time to the nanosecond (the id has only seconds, so jobs
# of one sweep, launched in the same second, would otherwise start in a random order)
date +%Y%m%d-%H%M%S.%N > "$D/order"
date +%s > "$D/created"
W="$(cat "$D/workdir")"
if [ ! -d "$W" ]; then rm -rf "$D"; echo "ERR: working folder does not exist on the server: $W"; exit 2; fi
MB="$(cat "$D/mbin")"
if ! grep -q '[^[:space:]]' "$D/env" 2>/dev/null; then
  if { [ ! -f "$MB" ] || [ ! -x "$MB" ]; } && ! command -v "$MB" >/dev/null 2>&1; then
    rm -rf "$D"; echo "ERR: MATLAB not found on the server: $MB  (New job -> MATLAB & job options -> Detect)"; exit 2
  fi
fi
# your own log file: the job folder's "log" becomes a link to it
LT="$(cat "$D/logtmpl" 2>/dev/null)"
if [ -n "$LT" ]; then
  P='{id}'; LT="${LT//"$P"/$ID}"
  P='{date}'; LT="${LT//"$P"/${ID%-*}}"
  case "$LT" in "~") LT="$HOME";; "~/"*) LT="$HOME/${LT:2}";; /*) ;; *) LT="$W/$LT";; esac
  if [ -d "$LT" ]; then rm -rf "$D"; echo "ERR: the log file name is a folder: $LT"; exit 2; fi
  if [ -e "$LT" ] && [ "$OVERWRITE" != 1 ]; then rm -rf "$D"; echo "ERR: LOGEXISTS:$LT"; exit 5; fi
  if ! mkdir -p -- "$(dirname -- "$LT")" 2>/dev/null || ! : > "$LT" 2>/dev/null; then
    rm -rf "$D"; echo "ERR: cannot create the log file $LT"; exit 2
  fi
  ln -s -- "$LT" "$D/log"
  printf '%s' "$LT" > "$D/logpath"
fi
# checksums (no copy) of the .m files next to the script, 3 levels deep: a queued job warns
# when one of them was edited before it started
CDIR="$(cat "$D/codedir" 2>/dev/null)"
if [ -n "$CDIR" ] && [ -d "$CDIR" ]; then
  ( cd "$CDIR" && find . -maxdepth 3 -not -path '*/.*' -type f \( -name '*.m' -o -name '*.mlx' \) \
      2>/dev/null | LC_ALL=C sort | head -n 2000 ) > "$D/code.list"
  [ -s "$D/code.list" ] &&
    ( cd "$CDIR" && tr '\n' '\0' < "$D/code.list" | xargs -0 md5sum -- ) > "$D/code.md5" 2>/dev/null
  rm -f "$D/code.list"
fi
M="$(cat "$D/maxrun" 2>/dev/null)"
case "$M" in ''|0|*[!0-9]*) ;; *) : > "$D/queued";; esac
cat > "$D/run.sh" <<'MRDASH_RUN_EOF'
@@RUNNER@@MRDASH_RUN_EOF
cat > "$D/tmux.sh" <<'MRDASH_TMUX_EOF'
@@TMUX@@MRDASH_TMUX_EOF
chmod +x "$D/run.sh" "$D/tmux.sh"
if [ "$MODE" = tmux ] && command -v tmux >/dev/null 2>&1; then
  echo tmux > "$D/mode"
  : > "$D/log"
  if ! tmux new-session -d -s "mrdash-$ID" -c "$D" "bash $(printf '%q' "$D/tmux.sh")" 2>"$D/tmux.err"; then
    E="$(tr '\n' ' ' < "$D/tmux.err")"; rm -rf "$D"
    echo "ERR: tmux could not start the job: $E"; exit 4
  fi
else
  echo detached > "$D/mode"
  # the whole subshell is redirected, so nothing keeps this SSH session open
  ( cd "$D" && exec setsid nohup bash "$D/run.sh" ) > "$D/log" 2>&1 < /dev/null &
fi
for i in $(seq 1 50); do [ -s "$D/pid" ] && break; sleep 0.1; done
printf 'ID\t%s\nPID\t%s\nMODE\t%s\nDIR\t%s\nLOG\t%s\n' "$ID" "$(cat "$D/pid" 2>/dev/null)" \
  "$(cat "$D/mode")" "$D" "$(cat "$D/logpath" 2>/dev/null)"
exit 0
'''.replace("@@RUNNER@@", RUNNER_SH).replace("@@TMUX@@", TMUX_SH)

# Runs every few seconds: kept free of extra processes per job (bash builtins only),
# so it stays fast with hundreds of old jobs.
POLL_SH = r'''
export LC_ALL=C
J="$(__home "$J")"; J="${J%/}"
printf 'NOW\t%s\n' "$(date +%s.%N)"
printf 'HOMEDIR\t%s\n' "$HOME"
NCPU="$(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo)"
printf 'HOST\t%s\t%s\t%s\t%s\n' "$(hostname)" "$NCPU" "$(getconf CLK_TCK)" "$(getconf PAGESIZE)"
read -r L1 L5 L15 _ < /proc/loadavg
printf 'LOAD\t%s\t%s\t%s\n' "$L1" "$L5" "$L15"
awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{printf "MEM\t%.0f\t%.0f\n", t, a}' /proc/meminfo
awk '/^cpu /{s=0; for(i=2;i<=NF;i++) s+=$i; printf "CPU\t%.0f\t%.0f\n", s, $5+$6; exit}' /proc/stat
df -Pk "$HOME" 2>/dev/null | awk 'NR==2{printf "DISK\t%s\t%s\t%s\n", $2, $3, $4}'
if command -v nvidia-smi >/dev/null 2>&1; then
  timeout 5 nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total \
    --format=csv,noheader,nounits 2>/dev/null |
    awk -F', *' 'NF>=5{printf "GPU\t%s\t%s\t%s\t%s\t%s\n", $1, $2, $3, $4, $5}'
fi
declare -A V
rd() {   # V[name] = the start of $D/name (300 characters, or $2), on one line (no subprocess)
  local v=""
  [ -s "$D/$1" ] && IFS= read -r -d '' -n "${2:-300}" v < "$D/$1"
  while [[ $v == *$'\n' ]]; do v="${v%$'\n'}"; done
  V[$1]="${v//[$'\t\n\r']/ }"
}
SIDS=""
ME="$(hostname)"
declare -A OTHER
if [ -d "$J" ]; then
  for D in "$J"/*/; do
    D="${D%/}"
    [ -f "$D/run.sh" ] || continue
    # whose job is it? (a home folder shared by several servers holds all their jobs)
    rd host; H="${V[host]}"
    if [ -n "$H" ] && [ "$H" != "$ME" ]; then OTHER[$H]=$(( ${OTHER[$H]:-0} + 1 )); continue; fi
    for f in pid sid created start end exit killed mode label stmt nice \
             order group glabel codechanged maxrun ver; do rd "$f"; done
    rd workdir 4096; rd logpath 4096
    PZ=0; [ -e "$D/paused" ] && PZ=1
    PID="${V[pid]}"; ALIVE=0; Q=0
    if [ -n "$PID" ] && [ -r "/proc/$PID/cmdline" ] &&
       tr '\0' ' ' < "/proc/$PID/cmdline" 2>/dev/null | grep -qF "$D/run.sh"; then
      ALIVE=1; [ -n "${V[sid]}" ] && SIDS="$SIDS ${V[sid]}"
      [ -e "$D/queued" ] && Q=1
    fi
    printf 'JOB\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "${D##*/}" "$D" "$PID" "$ALIVE" "${V[sid]}" "${V[created]}" "${V[start]}" "${V[end]}" \
      "${V[exit]}" "${V[killed]}" "${V[mode]}" "$Q" "${V[label]}" "${V[workdir]}" \
      "${V[stmt]}" "${V[nice]}" "${V[logpath]}" "$PZ" "${V[order]}" "${V[group]}" \
      "${V[glabel]}" "${V[codechanged]}" "${V[maxrun]}" "${V[ver]}"
  done
  # log sizes of all jobs in one go (-L: follow the link to your own log file)
  find -L "$J" -mindepth 2 -maxdepth 2 -name log -type f -printf 'LOGSZ\t%h\t%s\n' 2>/dev/null
  for H in "${!OTHER[@]}"; do printf 'OTHER\t%s\t%s\n' "$H" "${OTHER[$H]}"; done
fi
cat /proc/[0-9]*/stat 2>/dev/null | awk -v want="$SIDS" '
  BEGIN { n = split(want, w, " "); for (i = 1; i <= n; i++) W[w[i]] = 1 }
  {
    pid = $1; ism = index($0, "(MATLAB) ") > 0
    sub(/^.*\) /, "")
    s = $4; tk = $12 + $13
    if (s in W) { T[s] += tk; R[s] += $22; H[s] += $18; N[s]++ }
    if (ism) printf "PT\t%s\t%.0f\n", pid, tk
  }
  END { for (s in T) printf "SESS\t%s\t%.0f\t%.0f\t%d\t%d\n", s, T[s], R[s], H[s], N[s] }'
ps -u "$(id -u)" -o pid=,ppid=,pgid=,sid=,pcpu=,rss=,etimes=,nlwp=,comm=,args= 2>/dev/null | awk '
  $9 == "MATLAB" {
    a = $10; for (i = 11; i <= NF; i++) a = a " " $i
    printf "PROC\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n", $1, $2, $3, $4, $5, $6, $7, $8, substr(a, 1, 600)
  }'
exit 0
'''

KILL_SH = r'''
export LC_ALL=C
# a job folder of another server that shares this home folder: refuse (prints the reason)
not_mine() {
  local h=""
  [ -s "$1/host" ] && IFS= read -r h < "$1/host"
  h="${h//[[:space:]]/}"
  [ -n "$h" ] && [ "$h" != "$(hostname)" ] || return 1
  echo "ERR: job ${1##*/} runs on $h, not on $(hostname) - choose the server $h to $2 it"
}
J="$(__home "$J")"; J="${J%/}"
desc() { local c; for c in $(ps -o pid= --ppid "$1" 2>/dev/null); do echo "$c"; desc "$c"; done; }
case "$SIG" in TERM|KILL|INT) ;; *) echo "ERR: bad signal"; exit 2;; esac
if [ -n "$ID" ]; then
  case "$ID" in */*|.*) echo "ERR: bad job id"; exit 2;; esac
  D="$J/$ID"
  [ -d "$D" ] || { echo "ERR: job $ID not found"; exit 2; }
  not_mine "$D" stop && exit 2
  PID="$(cat "$D/pid" 2>/dev/null)"
  if [ -n "$PID" ] && tr '\0' ' ' < "/proc/$PID/cmdline" 2>/dev/null | grep -qF "$D/run.sh"; then
    PG="$(cat "$D/pgid" 2>/dev/null)"; [ -n "$PG" ] || PG="$PID"
    KIDS="$(desc "$PID")"
    [ -f "$D/killed" ] || date +%s > "$D/killed"
    # detached jobs have their own process group; in tmux the group also holds the
    # 'tee' that writes the log, which must survive to record the last lines
    [ "$(cat "$D/mode" 2>/dev/null)" = tmux ] || kill -s "$SIG" -- "-$PG" 2>/dev/null
    kill -s "$SIG" "$PID" $KIDS 2>/dev/null
    if [ "$SIG" = KILL ]; then
      rm -f "$D/queued"
      [ -f "$D/exit" ] || echo 137 > "$D/exit"
      [ -f "$D/end" ] || date +%s > "$D/end"
      tmux kill-session -t "mrdash-$ID" 2>/dev/null
    fi
    echo "RESULT	signalled"
  else
    echo "RESULT	not-running"
  fi
else
  [ -d "/proc/$PID" ] || { echo "RESULT	not-running"; exit 0; }
  OWN="$(ps -o uid= -p "$PID" | tr -d ' ')"
  [ "$OWN" = "$(id -u)" ] || { echo "ERR: process $PID does not belong to you"; exit 2; }
  KIDS="$(desc "$PID")"
  kill -s "$SIG" "$PID" $KIDS 2>/dev/null
  echo "RESULT	signalled"
fi
exit 0
'''

REMOVE_SH = r'''
# a job folder of another server that shares this home folder: refuse (prints the reason)
not_mine() {
  local h=""
  [ -s "$1/host" ] && IFS= read -r h < "$1/host"
  h="${h//[[:space:]]/}"
  [ -n "$h" ] && [ "$h" != "$(hostname)" ] || return 1
  echo "ERR: job ${1##*/} runs on $h, not on $(hostname) - choose the server $h to $2 it"
}
J="$(__home "$J")"; J="${J%/}"
case "$ID" in ""|*/*|.*) echo "ERR: bad job id"; exit 2;; esac
D="$J/$ID"
[ -d "$D" ] || { echo "RESULT	gone"; exit 0; }
not_mine "$D" remove && exit 2
PID="$(cat "$D/pid" 2>/dev/null)"
if [ -n "$PID" ] && tr '\0' ' ' < "/proc/$PID/cmdline" 2>/dev/null | grep -qF "$D/run.sh"; then
  echo "ERR: job $ID is still running - stop it first"; exit 2
fi
tmux kill-session -t "mrdash-$ID" 2>/dev/null
# a log file you named yourself lives outside this folder and is kept ("log" is only a link)
rm -rf -- "$D" && echo "RESULT	removed"
exit 0
'''

# Queue -> Move / Pause / Resume / Max jobs at once: one change per line of OPS,
# "pause <id>", "resume <id>", "maxrun <id> <n>", "order <id> <key>". Only queued jobs
# (their run.sh reads these files while it waits).
QUEUE_SH = r'''
export LC_ALL=C
not_mine() {
  local h=""
  [ -s "$1/host" ] && IFS= read -r h < "$1/host"
  h="${h//[[:space:]]/}"
  [ -n "$h" ] && [ "$h" != "$(hostname)" ] || return 1
  echo "ERR: job ${1##*/} runs on $h, not on $(hostname) - choose the server $h to change it"
}
J="$(__home "$J")"; J="${J%/}"
exec 9>>"$J/.queue.lock"; flock 9 2>/dev/null
n=0
while IFS=' ' read -r op id arg; do
  [ -n "$op" ] || continue
  case "$id" in ""|*/*|.*) echo "ERR: bad job id"; exit 2;; esac
  case "$op" in                                   # the change itself first: a bad one is an error
    pause|resume) ;;
    maxrun) case "$arg" in ''|*[!0-9]*) echo "ERR: bad number: $arg"; exit 2;; esac;;
    order)  case "$arg" in ''|*[!0-9A-Za-z.-]*) echo "ERR: bad queue key: $arg"; exit 2;; esac;;
    *)      echo "ERR: unknown queue change: $op"; exit 2;;
  esac
  D="$J/$id"
  [ -d "$D" ] || { echo "SKIP	$id	not found"; continue; }
  not_mine "$D" && exit 2
  if [ ! -e "$D/queued" ] || [ -f "$D/exit" ]; then echo "SKIP	$id	not waiting in the queue any more"; continue; fi
  case "$op" in
    pause)  : > "$D/paused";;
    resume) rm -f "$D/paused";;
    maxrun) printf '%s' "$arg" > "$D/maxrun";;
    order)  printf '%s' "$arg" > "$D/order";;
  esac
  n=$((n + 1))
done <<< "$OPS"
exec 9>&-
echo "RESULT	$n"
exit 0
'''

# the launch settings of one job, for "Edit & run" (values base64-encoded, one per line)
JOBINFO_SH = r'''
J="$(__home "$J")"; J="${J%/}"
case "$ID" in ""|*/*|.*) echo "ERR: bad job id"; exit 2;; esac
D="$J/$ID"
[ -d "$D" ] || { echo "ERR: job $ID not found on the server"; exit 2; }
for f in mbin flags nice env batch mode maxrun onfinish logtmpl stmt workdir label; do
  [ -f "$D/$f" ] && printf '%s\t%s\n' "$f" "$(base64 < "$D/$f" | tr -d '\n')"
done
exit 0
'''

LOG_SH = r'''
J="$(__home "$J")"; J="${J%/}"
case "$ID" in ""|*/*|.*) echo "ERR: bad job id"; exit 2;; esac
L="$J/$ID/log"
SZ=0; [ -f "$L" ] && SZ="$(stat -L -c %s "$L")"
if [ "$OFF" -lt 0 ] || [ "$OFF" -gt "$SZ" ]; then
  START=$(( SZ > MAXB ? SZ - MAXB : 0 ))
else
  START="$OFF"
fi
printf 'SIZE\t%s\nSTART\t%s\n@@DATA@@\n' "$SZ" "$START"
if [ -f "$L" ]; then tail -c +"$((START + 1))" "$L" | head -c "$MAXB"; fi
exit 0
'''

# Read-only: the new part of several jobs' logs in one go, for the warning/error
# counts in the job list. REQ has one line per job: "<id> <offset> <max>".
# Each answer is one line: LOG <id> <size> <start> <base64 of the bytes from start>.
SCAN_SH = r'''
J="$(__home "$J")"; J="${J%/}"
printf '%s\n' "$REQ" | while read -r ID OFF MAXB; do
  case "$ID" in ""|*/*|.*) continue;; esac
  case "$OFF$MAXB" in *[!0-9]*) continue;; esac
  L="$J/$ID/log"
  SZ=0; [ -f "$L" ] && SZ="$(stat -L -c %s "$L" 2>/dev/null || echo 0)"
  START="$OFF"; [ "$START" -gt "$SZ" ] && START=0
  printf 'LOG\t%s\t%s\t%s\t' "$ID" "$SZ" "$START"
  if [ "$SZ" -gt "$START" ]; then tail -c +"$((START + 1))" "$L" | head -c "$MAXB" | base64 -w0; fi
  printf '\n'
done
exit 0
'''

# copy your public key into ~/.ssh/authorized_keys on the server (no duplicates)
INSTALL_KEY_SH = r'''
umask 077
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" || { echo "ERR: cannot create ~/.ssh"; exit 2; }
A="$HOME/.ssh/authorized_keys"
touch "$A" && chmod 600 "$A" || { echo "ERR: cannot write $A"; exit 2; }
if grep -qxF "$KEY" "$A"; then echo "RESULT	present"; exit 0; fi
[ -s "$A" ] && [ -n "$(tail -c 1 "$A")" ] && echo >> "$A"
printf '%s\n' "$KEY" >> "$A" && echo "RESULT	added"
exit 0
'''

LS_SH = r'''
P="$(__home "$P")"
[ -n "$P" ] || P="$HOME"
cd -- "$P" 2>/dev/null || { echo "ERR: cannot open folder: $P"; exit 2; }
printf 'PWD\t%s\n' "$PWD"
find . -mindepth 1 -maxdepth 1 -printf '%Y\t%s\t%T@\t%f\n' 2>/dev/null
exit 0
'''

DETECT_SH = r'''
printf 'HOST\t%s\t%s\t%s\n' "$(hostname)" "$(nproc 2>/dev/null)" "$(uname -sr)"
printf 'TMUX\t%s\n' "$(command -v tmux 2>/dev/null)"
printf 'HOME\t%s\n' "$HOME"
{
  command -v matlab 2>/dev/null
  timeout 10 bash -lc 'command -v matlab' 2>/dev/null </dev/null | tail -n 1
  timeout 10 bash -ic 'command -v matlab' 2>/dev/null </dev/null | tail -n 1
  ls -d /usr/local/MATLAB/*/bin/matlab /opt/MATLAB/*/bin/matlab /opt/matlab*/bin/matlab \
        /usr/local/matlab*/bin/matlab "$HOME"/MATLAB/*/bin/matlab 2>/dev/null
} | while read -r c; do
  case "$c" in /*) [ -x "$c" ] || continue;; *) continue;; esac
  r="$(readlink -f "$c")"; root="$(dirname "$(dirname "$r")")"
  rel="$(sed -n 's:.*<release>\(.*\)</release>.*:\1:p' "$root/VersionInfo.xml" 2>/dev/null | head -n 1)"
  printf 'MATLAB\t%s\t%s\n' "$c" "$rel"
done | sort -u
exit 0
'''


# --------------------------------------------------------------------------
# Status logic (shared by GUI and tests)
# --------------------------------------------------------------------------
def _num(text, cast=float, default=None):
    try:
        return cast(text)
    except (TypeError, ValueError):
        return default


def job_status(job: dict, now: float) -> str:
    """queued | paused | running | stopping | finished | failed | killed | starting | lost"""
    if job["alive"]:
        if job["killed"]:
            return "stopping"
        if job.get("queued"):
            return "paused" if job.get("paused") else "queued"
        return "running"
    if job["exit"] is not None:
        if job["killed"]:
            return "killed"
        return "finished" if job["exit"] == 0 else "failed"
    if job["killed"]:
        return "killed"
    created = job["created"] or 0
    if not job["pid"] and now - created < 30:
        return "starting"
    return "lost"   # e.g. the server rebooted, or the process was killed outside the dashboard


# --------------------------------------------------------------------------
# The connection
# --------------------------------------------------------------------------
NEVER = float("-inf")                # a time.monotonic() that is always long ago
NO_SSH = "The 'ssh' program is missing: sudo apt install openssh-client"


class Remote:
    """Talks to one server."""

    def __init__(self, srv: Server, local: bool = False):
        self.srv = srv
        self.test_mode = local        # `mrdash --local`: every server runs on this PC
        self._lock = threading.Lock()
        self._last_master_check = NEVER

    @property
    def local(self) -> bool:
        """True = run with bash on this PC instead of ssh ("this PC", or test mode)."""
        return self.test_mode or self.srv.local

    # ---- ssh plumbing --------------------------------------------------
    @property
    def target(self) -> str:
        return self.srv.target

    def describe(self) -> str:
        if self.srv.local:
            return "this computer, no SSH"
        return "this PC (test mode)" if self.test_mode else self.target

    @staticmethod
    def control_path() -> str:
        base = os.environ.get("XDG_RUNTIME_DIR")
        if not base or not os.path.isdir(base):
            base = os.path.expanduser("~/.ssh")
            os.makedirs(base, mode=0o700, exist_ok=True)
        return os.path.join(base, "mrdash-%C")

    def ssh_options(self, batch: bool = True) -> list[str]:
        opts = ["-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
                "-o", f"ControlPath={self.control_path()}"]
        if batch:
            opts += ["-o", "BatchMode=yes"]
        if self.srv.port and int(self.srv.port) != 22:
            opts += ["-p", str(int(self.srv.port))]
        if self.srv.identity_file.strip():
            opts += ["-i", os.path.expanduser(self.srv.identity_file.strip())]
        return opts

    def _explain(self, err: str) -> str:
        return explain_ssh_error(err, self.target, self.srv.host, int(self.srv.port or 22))

    @staticmethod
    def _askpass_env() -> dict | None:
        """Environment that makes ssh ask its questions through our dialog (None = not possible)."""
        if not ASKPASS or ssh_version() < (8, 4):      # SSH_ASKPASS_REQUIRE needs OpenSSH 8.4
            return None
        env = dict(os.environ)
        env.update(SSH_ASKPASS=ASKPASS, SSH_ASKPASS_REQUIRE="force")
        return env

    def _need_host(self) -> None:
        if not self.local and not self.srv.host.strip():
            raise ConnectionFailed(f"No host is set for “{self.srv.label}”. Add one in Settings → Servers.")

    def ensure_master(self, force: bool = False, interactive: bool = False) -> None:
        """Open (or check) the shared background SSH connection.

        interactive=True (only from "Test connection"): ssh may ask about an unknown
        host key or a key passphrase through a dialog. Passwords are never used here:
        the dashboard itself always logs in with a key. Background refreshes are never
        interactive, so no dialog can pop up out of nowhere."""
        if self.local:
            return
        env = self._askpass_env() if interactive else None
        with self._lock:
            if not force and time.monotonic() - self._last_master_check < 60:
                return
            self._last_master_check = time.monotonic()
            try:
                if subprocess.run(["ssh", *self.ssh_options(), "-O", "check", self.target],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass                                    # it hangs: open a new one
            except FileNotFoundError:
                self._last_master_check = NEVER
                raise ConnectionFailed(NO_SSH) from None
            opts = self.ssh_options(batch=env is None)
            if env is not None:
                opts += ["-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no"]
            # stderr goes to a temp file (not a pipe) so the background master
            # process can never keep our pipe open.
            with tempfile.TemporaryFile() as err:
                try:
                    p = subprocess.run(
                        ["ssh", *opts, "-o", "ControlMaster=yes",
                         "-o", "ControlPersist=30m", "-f", "-N", self.target],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=err, timeout=300 if env is not None else 30, env=env)
                except subprocess.TimeoutExpired:
                    self._last_master_check = NEVER
                    raise ConnectionFailed(self._explain("connection timed out"))
                if p.returncode != 0:
                    err.seek(0)
                    self._last_master_check = NEVER
                    raise ConnectionFailed(self._explain(err.read().decode(errors="replace")))

    def close(self) -> None:
        """Close the shared connection (running jobs are NOT affected)."""
        if self.local:
            return
        try:
            subprocess.run(["ssh", *self.ssh_options(), "-O", "exit", self.target],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except Exception:
            pass

    def _command(self, remote_cmd: str) -> list[str]:
        if self.local:
            return ["bash", "-c", remote_cmd]
        return ["ssh", *self.ssh_options(), "-o", "ControlMaster=no", self.target, remote_cmd]

    def run(self, script: str, timeout: float = 40, binary: bool = False):
        """Run a bash script on the server and return what it printed."""
        self._need_host()
        if not self.local:
            try:
                self.ensure_master()
            except ConnectionFailed as exc:
                # A clear reason (offline, no key, unknown host key...) would only fail again
                # on a direct connection - after another full timeout. Report it now.
                if not str(exc).startswith(GENERIC_SSH_HINT):
                    raise
        try:
            p = subprocess.run(self._command("bash -s"), input=(PRELUDE + script).encode(),
                               capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._last_master_check = NEVER
            raise RemoteError(f"The server did not answer within {timeout:.0f} s.")
        except FileNotFoundError:
            raise ConnectionFailed(NO_SSH)
        out, err = p.stdout, p.stderr.decode(errors="replace").strip()
        i = out.find(MARK.encode())
        if i < 0:
            self._last_master_check = NEVER
            if p.returncode == 255 or not self.local:
                raise ConnectionFailed(self._explain(err))
            raise RemoteError(err or f"remote command failed (exit {p.returncode})")
        body = out[i + len(MARK) + 1:]
        if p.returncode != 0:
            text = body.decode(errors="replace")
            errs = [ln[4:].strip() for ln in text.splitlines() if ln.startswith("ERR:")]
            raise RemoteError(errs[-1] if errs else (err or text.strip() or
                                                    f"remote script failed (exit {p.returncode})"))
        return body if binary else body.decode(errors="replace")

    @staticmethod
    def _kv(text: str) -> dict:
        out = {}
        for line in text.splitlines():
            if "\t" in line:
                k, v = line.split("\t", 1)
                out[k] = v
        return out

    # ---- actions ---------------------------------------------------------
    def poll(self) -> dict:
        text = self.run(_vars(J=self.srv.jobs_dir) + POLL_SH, timeout=30)
        sizes: dict[str, int] = {}
        d = {"jobs": [], "procs": [], "gpus": [], "sess": {}, "pticks": {}, "other_hosts": {},
             "now": time.time(), "home": "", "host": "?", "ncpu": 1, "clk": 100, "page": 4096,
             "load": (0.0, 0.0, 0.0), "mem": (0, 0), "cpu": None, "disk": None}
        for line in text.splitlines():
            f = line.split("\t")
            tag = f[0]
            if tag == "NOW":
                d["now"] = _num(f[1], float, time.time())
            elif tag == "HOMEDIR" and len(f) >= 2:
                d["home"] = f[1]
            elif tag == "HOST" and len(f) >= 5:
                d["host"] = f[1]
                d["ncpu"] = _num(f[2], int, 1) or 1
                d["clk"] = _num(f[3], int, 100) or 100
                d["page"] = _num(f[4], int, 4096) or 4096
            elif tag == "LOAD" and len(f) >= 4:
                d["load"] = tuple(_num(x, float, 0.0) for x in f[1:4])
            elif tag == "MEM" and len(f) >= 3:
                d["mem"] = (_num(f[1], float, 0) * 1024, _num(f[2], float, 0) * 1024)
            elif tag == "CPU" and len(f) >= 3:
                d["cpu"] = (_num(f[1], float, 0), _num(f[2], float, 0))
            elif tag == "DISK" and len(f) >= 4:
                d["disk"] = tuple(_num(x, float, 0) * 1024 for x in f[1:4])
            elif tag == "GPU" and len(f) >= 6:
                d["gpus"].append({"index": f[1], "name": f[2], "util": _num(f[3], float, 0),
                                  "mem_used": _num(f[4], float, 0), "mem_total": _num(f[5], float, 0)})
            elif tag == "JOB" and len(f) >= 18:
                d["jobs"].append({
                    "id": f[1], "dir": f[2], "pid": _num(f[3], int), "alive": f[4] == "1",
                    "sid": _num(f[5], int), "created": _num(f[6], float),
                    "start": _num(f[7], float), "end": _num(f[8], float),
                    "exit": _num(f[9], int), "killed": bool(f[10].strip()),
                    "mode": f[11] or "detached", "queued": f[12] == "1", "logsize": 0,
                    "label": f[13], "workdir": f[14], "stmt": f[15], "nice": f[16],
                    "logpath": f[17]})
                x = f[18:25] + [""] * (25 - len(f))          # queue, sweep and code fields
                d["jobs"][-1].update({
                    "paused": x[0] == "1", "order": x[1], "group": x[2], "glabel": x[3],
                    "codechanged": x[4].strip(), "maxrun": _num(x[5], int, 0), "ver": x[6]})
            elif tag == "LOGSZ" and len(f) >= 3:
                sizes[posixpath.basename(f[1])] = _num(f[2], int, 0)
            elif tag == "OTHER" and len(f) >= 3:
                # jobs of other servers that share this home folder (not listed here)
                d["other_hosts"][f[1]] = _num(f[2], int, 0)
            elif tag == "SESS" and len(f) >= 6:
                d["sess"][_num(f[1], int)] = {
                    "ticks": _num(f[2], float, 0), "rss": _num(f[3], float, 0),
                    "threads": _num(f[4], int, 0), "nproc": _num(f[5], int, 0)}
            elif tag == "PT" and len(f) >= 3:
                d["pticks"][_num(f[1], int)] = _num(f[2], float, 0)
            elif tag == "PROC" and len(f) >= 10:
                d["procs"].append({
                    "pid": _num(f[1], int), "ppid": _num(f[2], int), "pgid": _num(f[3], int),
                    "sid": _num(f[4], int), "pcpu": _num(f[5], float, 0.0),
                    "rss": _num(f[6], float, 0) * 1024, "etime": _num(f[7], float, 0),
                    "threads": _num(f[8], int, 0), "args": f[9]})
        for j in d["jobs"]:
            j["logsize"] = sizes.get(j["id"], 0)
            j["status"] = job_status(j, d["now"])
        d["jobs"].sort(key=lambda j: j["id"], reverse=True)   # newest first
        return d

    def _launch(self, script: str) -> dict:
        try:
            out = self._kv(self.run(script + LAUNCH_SH, timeout=60))
        except RemoteError as exc:
            msg = str(exc)
            if msg.startswith("LOGEXISTS:"):
                raise LogExists(msg[len("LOGEXISTS:"):]) from None
            raise
        log.info("launched job %s on %s (pid %s, %s)", out.get("ID"), self.srv.label,
                 out.get("PID"), out.get("MODE"))
        if out.get("NOTIFY", "ok") != "ok":
            log.warning("notification settings not written on %s: %s", self.srv.label, out["NOTIFY"])
        return out

    def _notify_prefix(self, notify: dict | None) -> str:
        """With every launch, the server gets the current Settings -> Notifications
        (a failure there does not stop the launch)."""
        if notify is None:
            return ""
        return (_vars(NJ=self.srv.jobs_dir, NCONF=notify_conf(notify)) + NOTIFY_FN
                + "mrdash_notify_sync || true\n")

    def launch(self, *, workdir: str, stmt: str, label: str = "", matlab_bin: str = "",
               flags: str = "", nice: int = 0, env: str = "", batch: bool = True,
               mode: str = "tmux", log_template: str = "", max_running: int = 0,
               on_finish: str = "", overwrite: bool = False, notify: dict | None = None,
               group: str = "", group_label: str = "", code_dir: str = "") -> dict:
        script = self._notify_prefix(notify) + _vars(
            J=self.srv.jobs_dir, CLONE="", WD=workdir, STMT=stmt,
            MBIN=matlab_bin or "matlab", FLAGS=flags, NICE=int(nice),
            ENVSETUP=env, LABEL=label, BATCH="1" if batch else "0", MODE=mode,
            LOGT=log_template, MAXRUN=max(0, int(max_running)), ONFINISH=on_finish,
            OVERWRITE="1" if overwrite else "0", GROUP=group, GLABEL=group_label,
            CODEDIR=code_dir, VER=APP_VERSION)
        return self._launch(script)

    def relaunch(self, job_id: str, mode: str, overwrite: bool = False,
                 notify: dict | None = None) -> dict:
        script = self._notify_prefix(notify) + _vars(
            J=self.srv.jobs_dir, CLONE=job_id, WD="", STMT="", MBIN="", FLAGS="",
            NICE="0", ENVSETUP="", LABEL="", BATCH="1", MODE=mode, LOGT="",
            MAXRUN="0", ONFINISH="", OVERWRITE="1" if overwrite else "0", GROUP="", GLABEL="",
            CODEDIR="", VER=APP_VERSION)
        return self._launch(script)

    def queue_change(self, changes: list[tuple]) -> dict:
        """Change queued jobs: ("pause", id), ("resume", id), ("maxrun", id, n), ("order", id, key).
        Returns {"changed": n, "skipped": [(id, why), ...]}."""
        lines = []
        for c in changes:
            op, jid, *arg = c
            ok = (op in ("pause", "resume") and not arg
                  or op == "maxrun" and len(arg) == 1 and str(arg[0]).isdigit()
                  or op == "order" and len(arg) == 1 and re.fullmatch(r"[0-9A-Za-z.-]+", str(arg[0])))
            if not ok or not re.fullmatch(r"[0-9A-Za-z-]+", str(jid)):
                raise ValueError(f"bad queue change: {c}")
            lines.append(" ".join([op, jid, *(str(a) for a in arg)]))
        text = self.run(_vars(J=self.srv.jobs_dir, OPS="\n".join(lines)) + QUEUE_SH)
        out = {"changed": 0, "skipped": []}
        for line in text.splitlines():
            f = line.split("\t")
            if f[0] == "RESULT" and len(f) >= 2:
                out["changed"] = _num(f[1], int, 0)
            elif f[0] == "SKIP" and len(f) >= 3:
                out["skipped"].append((f[1], f[2]))
        log.info("queue change on %s: %s -> %s", self.srv.label, lines, out)
        return out

    def sync_notify(self, notify: dict) -> None:
        """Write Settings -> Notifications to the server (<jobs dir>/.notify/, only you can read it)."""
        self.run(_vars(NJ=self.srv.jobs_dir, NCONF=notify_conf(notify)) + NOTIFY_SYNC_SH)
        log.info("notification settings written on %s", self.srv.label)

    def test_notify(self, notify: dict) -> str:
        """Send a test message from the server with these settings (the saved ones are
        not changed). Returns what the sender printed; raises RemoteError if it failed."""
        text = self.run(_vars(NJ=self.srv.jobs_dir, NCONF=notify_conf(notify)) + NOTIFY_TEST_SH,
                        timeout=90)
        rc, lines = "", []
        for line in text.splitlines():
            if line.startswith("RC\t"):
                rc = line[3:].strip()
            elif line.startswith("OUT\t"):
                lines.append(line[4:])
        msg = "\n".join(ln for ln in lines if ln.strip())
        if rc != "0":
            raise RemoteError(msg or f"the test message could not be sent (exit {rc or '?'})")
        return msg or "sent"

    def kill_job(self, job_id: str, sig: str = "TERM") -> str:
        out = self._kv(self.run(_vars(J=self.srv.jobs_dir, ID=job_id, PID="", SIG=sig) + KILL_SH))
        log.info("SIG%s to job %s on %s: %s", sig, job_id, self.srv.label, out.get("RESULT", ""))
        return out.get("RESULT", "")

    def kill_pid(self, pid: int, sig: str = "TERM") -> str:
        out = self._kv(self.run(_vars(J=self.srv.jobs_dir, ID="", PID=int(pid), SIG=sig) + KILL_SH))
        return out.get("RESULT", "")

    def remove_job(self, job_id: str) -> str:
        res = self._kv(self.run(_vars(J=self.srv.jobs_dir, ID=job_id) + REMOVE_SH)).get("RESULT", "")
        log.info("removed job %s on %s: %s", job_id, self.srv.label, res)
        return res

    def job_settings(self, job_id: str) -> dict:
        """The New job options a job was started with (keys as in JOB_OPTION_DEFAULTS), and its
        complete stmt, workdir and label (the job list has only the start of a long one)."""
        raw = {}
        for line in self.run(_vars(J=self.srv.jobs_dir, ID=job_id) + JOBINFO_SH).splitlines():
            k, sep, v = line.partition("\t")
            if sep:
                try:
                    raw[k] = base64.b64decode(v).decode("utf-8", "replace")
                except ValueError:
                    pass
        out: dict = {}
        text = {"mbin": "matlab_bin", "flags": "matlab_flags", "env": "env_setup",
                "onfinish": "on_finish", "logtmpl": "log_file",
                "stmt": "stmt", "workdir": "workdir", "label": "label"}
        for k, name in text.items():
            if k in raw:
                out[name] = raw[k].strip()
        if "nice" in raw:
            out["nice"] = _num(raw["nice"].strip(), int, 19)
        if "maxrun" in raw:
            out["max_running"] = _num(raw["maxrun"].strip(), int, 0)
        if "batch" in raw:
            out["use_batch"] = raw["batch"].strip() != "0"
        if "mode" in raw:
            out["launch_mode"] = "tmux" if raw["mode"].strip() == "tmux" else "detached"
        return out

    def read_log(self, job_id: str, offset: int, max_bytes: int) -> tuple[int, int, bytes]:
        """Return (file_size, start_offset, data). offset=-1 means 'the last max_bytes'."""
        raw = self.run(_vars(J=self.srv.jobs_dir, ID=job_id, OFF=int(offset),
                             MAXB=int(max_bytes)) + LOG_SH, binary=True)
        head, _, data = raw.partition(b"@@DATA@@\n")
        kv = self._kv(head.decode(errors="replace"))
        return int(kv.get("SIZE", 0)), int(kv.get("START", 0)), data

    def scan_logs(self, requests) -> dict[str, tuple[int, int, bytes]]:
        """Read only: the new part of several logs at once. requests: [(job id, offset, max
        bytes)] -> {job id: (file size, start offset, data)}. start < offset: the log was
        replaced (Run again with the same log file) and is read from the beginning."""
        lines = [f"{jid} {max(0, int(off))} {max(1, int(mx))}" for jid, off, mx in requests
                 if re.fullmatch(r"\w[\w.-]*", jid or "")]
        if not lines:
            return {}
        text = self.run(_vars(J=self.srv.jobs_dir, REQ="\n".join(lines)) + SCAN_SH, timeout=60)
        out: dict[str, tuple[int, int, bytes]] = {}
        for line in text.splitlines():
            f = line.split("\t")
            if len(f) >= 5 and f[0] == "LOG":
                try:
                    data = base64.b64decode(f[4]) if f[4] else b""
                except ValueError:
                    continue
                out[f[1]] = (_num(f[2], int, 0) or 0, _num(f[3], int, 0) or 0, data)
        return out

    def listdir(self, path: str) -> tuple[str, list[dict]]:
        text = self.run(_vars(P=path) + LS_SH)
        cwd, entries = path, []
        for line in text.splitlines():
            f = line.split("\t")
            if f[0] == "PWD" and len(f) >= 2:
                cwd = f[1]
            elif len(f) >= 4 and len(f[0]) == 1:
                entries.append({"type": f[0], "size": _num(f[1], int, 0),
                                "mtime": _num(f[2], float, 0), "name": f[3]})
        return cwd, entries

    def detect(self) -> dict:
        info = {"host": "", "ncpu": "", "kernel": "", "tmux": "", "home": "", "matlab": []}
        for line in self.run(DETECT_SH, timeout=60).splitlines():
            f = line.split("\t")
            if f[0] == "HOST" and len(f) >= 4:
                info.update(host=f[1], ncpu=f[2], kernel=f[3])
            elif f[0] == "TMUX" and len(f) >= 2:
                info["tmux"] = f[1]
            elif f[0] == "HOME" and len(f) >= 2:
                info["home"] = f[1]
            elif f[0] == "MATLAB" and len(f) >= 3:
                info["matlab"].append({"path": f[1], "release": f[2]})
        # keep each real install once (prefer the nicest-looking path)
        seen, uniq = set(), []
        for m in sorted(info["matlab"], key=lambda m: (len(m["path"]), m["path"])):
            key = (m["release"], posixpath.dirname(posixpath.dirname(m["path"])))
            if key not in seen:
                seen.add(key)
                uniq.append(m)
        info["matlab"] = uniq
        return info

    def download(self, remote_path: str, local_dir: str) -> str:
        """Copy a file or folder from the server into local_dir; returns the local path."""
        remote_path = remote_path.rstrip("/") or "/"
        parent, name = posixpath.split(remote_path)
        if not name:
            raise RemoteError("Choose a file or folder, not /")
        os.makedirs(local_dir, exist_ok=True)
        self._need_host()
        if not self.local:
            try:
                self.ensure_master()
            except ConnectionFailed as exc:
                if not str(exc).startswith(GENERIC_SSH_HINT):
                    raise
        remote_cmd = f"tar -C {shell_path(parent or '/')} -cf - -- {shlex.quote(name)}"
        with tempfile.TemporaryFile() as err:      # not a pipe: a full one would block the copy
            src = subprocess.Popen(self._command(remote_cmd), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=err)
            try:
                p = subprocess.run(["tar", "-C", local_dir, "-xf", "-"], stdin=src.stdout,
                                   capture_output=True)
            finally:
                src.stdout.close()
                src.wait()
            src_err = _error_text(err)
        if src.returncode != 0:
            if src.returncode == 255 and not self.local:
                raise ConnectionFailed(self._explain(src_err))
            raise RemoteError(f"Download failed: {src_err or 'exit code %d' % src.returncode}")
        if p.returncode != 0:
            raise RemoteError("Could not unpack the download here: "
                              + p.stderr.decode(errors="replace").strip())
        log.info("downloaded %s:%s -> %s", self.srv.label, remote_path, local_dir)
        return os.path.join(local_dir, name)

    def install_key(self, pubkey_path: str) -> str:
        """Add your public key to ~/.ssh/authorized_keys on the server.

        This is the one place where a password is used: ssh asks for it through the
        dialog (SSH_ASKPASS), once. Returns 'added' or 'present'."""
        if self.local:
            return "present"
        self._need_host()
        with open(pubkey_path, encoding="utf-8") as f:
            key = f.read().strip()
        if not key.startswith(("ssh-", "ecdsa-", "sk-")):
            raise RemoteError(f"{pubkey_path} does not look like an SSH public key")
        env = self._askpass_env()
        if env is None:
            raise RemoteError(
                "Your ssh program is too old to ask for the password in a window "
                "(OpenSSH 8.4 or newer is needed). Run this once in a terminal instead:\n\n"
                f"    ssh-copy-id -i {pubkey_path} "
                + (f"-p {self.srv.port} " if int(self.srv.port or 22) != 22 else "") + self.target)
        cmd = ["ssh", *self.ssh_options(batch=False), "-o", "ControlMaster=no",
               "-o", "ControlPath=none", "-o", "NumberOfPasswordPrompts=3", self.target, "bash -s"]
        try:
            p = subprocess.run(cmd, input=(PRELUDE + _vars(KEY=key) + INSTALL_KEY_SH).encode(),
                               capture_output=True, timeout=300, env=env)
        except subprocess.TimeoutExpired:
            raise ConnectionFailed(self._explain("connection timed out"))
        out = p.stdout.decode(errors="replace")
        if MARK not in out:
            raise ConnectionFailed(self._explain(p.stderr.decode(errors="replace")))
        body = out.split(MARK, 1)[1]
        errs = [ln[4:].strip() for ln in body.splitlines() if ln.startswith("ERR:")]
        if p.returncode != 0 or errs:
            raise RemoteError(errs[-1] if errs else f"key setup failed (exit {p.returncode})")
        res = self._kv(body).get("RESULT", "")
        log.info("key %s on %s: %s", pubkey_path, self.srv.label, res)
        self._last_master_check = NEVER
        return res

    def upload(self, local_path: str, remote_dir: str) -> str:
        """Copy a file or folder from this PC into remote_dir (created if needed)."""
        local_path = os.path.abspath(local_path.rstrip("/"))
        parent, name = os.path.split(local_path)
        qd = shell_path(remote_dir)
        remote_cmd = f"mkdir -p -- {qd} && tar -C {qd} -xf -"
        self._need_host()
        if not self.local:
            try:
                self.ensure_master()
            except ConnectionFailed:
                pass
        with tempfile.TemporaryFile() as err:      # not a pipe: a full one would block the copy
            tar = subprocess.Popen(["tar", "-C", parent, "-cf", "-", "--", name],
                                   stdout=subprocess.PIPE, stderr=err)
            try:
                p = subprocess.run(self._command(remote_cmd), stdin=tar.stdout,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            finally:
                tar.stdout.close()
                tar.wait()
            tar_err = _error_text(err)
        if tar.returncode != 0:
            raise RemoteError(f"Could not read {local_path}: {tar_err}")
        if p.returncode != 0:
            msg = p.stderr.decode(errors="replace").strip()
            if p.returncode == 255 and not self.local:
                raise ConnectionFailed(self._explain(msg))
            raise RemoteError(f"Upload failed: {msg or 'exit code %d' % p.returncode}")
        return posixpath.join(remote_dir.rstrip("/") or "/", name)

    # ---- for opening a terminal on the server -----------------------------
    def interactive_ssh(self, remote_cmd: str) -> list[str]:
        if self.local:
            return ["bash", "-c", remote_cmd]
        return ["ssh", "-t", *self.ssh_options(batch=False), "-o", "ControlMaster=no",
                self.target, remote_cmd]
