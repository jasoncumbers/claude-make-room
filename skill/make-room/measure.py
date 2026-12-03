#!/usr/bin/env python3
"""make-room's helper: measure what is using the disk, list what could go, and (only with --confirmed) move or
delete exactly the paths you name. Standard library only, Python 3.8+. macOS first; on Linux everything works except
the Time Machine parts, which are skipped.

    measure.py config [--init]              the settings in use and where they came from; --init writes a starter file
    measure.py state [--json]               free space, the Trash, local snapshots and last backup (macOS), busy apps,
                                            archive drives, and the verdict (HOLD or clear)
    measure.py scan [--json OUT]            candidates in your scan and cache folders, allocated sizes, verdicts
    measure.py check-dest NAME              can this archive destination take files right now?
    measure.py prove SRC DST [--sample-mb N]   compare a file or folder with its copy, byte for byte, cache off
    measure.py move PATH --to NAME [--confirmed]   copy to an archive destination, verify every byte read back from
                                            the drive, then delete the original
    measure.py delete PATH... [--confirmed] delete exactly these paths, each one checked first
    measure.py snapshots [--delete --confirmed]   macOS local Time Machine snapshots, deleted only after a recent backup

Without --confirmed, move, delete and snapshots only print what they would do.

Why not `du`: it counts every copy-on-write clone (APFS, btrfs) as a full copy, so its total can promise space that
deleting never frees. Sizes here are allocated bytes, hard links counted once, and are an UPPER BOUND on what deleting
frees. Only free space measured before and after says what really came back.

Why no drive listing (`mount`, `diskutil list`, `lsof`): one unplugged or hung external drive can freeze all of them.
This tool reads free space with statvfs and gives every outside command a hard timeout.
"""
import argparse
import datetime
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IS_MAC = sys.platform == "darwin"
HOME = Path(os.path.realpath(str(Path.home())))
GB = 1e9
F_NOCACHE = 48        # macOS fcntl: reads skip the cache
F_FULLFSYNC = 51      # macOS fcntl: flush to the drive itself, not just its cache

DEFAULTS = {
    "scan": ["~/Downloads", "~/Movies"],
    "caches": ["~/Library/Caches", "~/.cache", "~/.npm/_cacache"],
    "archive_destinations": [],
    "never_touch": [],
    "backup_drives": [],
    "hold_if_running": [],
    "recent_days": 7,
    "old_after_days": 30,
    "large_file_mb": 500,
    "target_free_gb": None,
    "snapshot_backup_max_hours": 24,
    "leave_note": True,
}

# Never scanned, moved or deleted, whatever the settings say.
SYSTEM_ROOTS = ["/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/var", "/private", "/opt",
                "/boot", "/dev", "/proc", "/sys", "/run", "/snap", "/lib", "/lib32", "/lib64", "/cores", "/nix", "/root",
                "/srv"]
# Inside the home folder: secrets, the keychain, and cloud-synced folders (deleting there deletes the cloud copy too,
# and a file you see may be only a placeholder).
HOME_PROTECTED = [".ssh", ".gnupg", ".config", "Library/Keychains", "Library/Mobile Documents", "Library/CloudStorage",
                  "Library/Application Support", "Library/Containers", "Library/Group Containers", "Library/Mail",
                  "Library/Messages", "Library/Photos", "Pictures/Photos Library.photoslibrary", ".local/share/keyrings",
                  "Dropbox", "OneDrive", "Google Drive", "iCloud Drive"]
TEMP_ROOTS = [Path(os.path.realpath(t)) for t in (tempfile.gettempdir(), "/tmp", "/var/tmp")]
INSTALLER_EXT = (".dmg", ".pkg", ".iso", ".xip", ".zip", ".tar.gz", ".tgz", ".tar.xz", ".7z", ".rar", ".msi", ".exe",
                 ".appimage", ".deb", ".rpm")
SKIP_NAMES = {".DS_Store", ".localized", ".Trashes", ".Spotlight-V100", ".fseventsd"}


# ---------------------------------------------------------------- small helpers

def run(cmd, timeout=20):
    """(rc, text) of a command with a hard timeout; (None, why) when it hangs or is missing."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"no answer in {timeout}s"
    except OSError as e:
        return None, str(e)


def gbs(n):
    return f"{n / GB:.2f} GB"


# ---------------------------------------------------------------- paths: ONE way to compare them
#
# Every check goes through canon() and inside()/same(). A path is never compared as typed: "a/foo/..", "a//b", "./a"
# and a different letter case can all name the same folder, and a check that compares text would wave them through
# while the delete acts on the real folder. canon() collapses "." / ".." / repeated slashes and resolves symlinks in
# the parent folders; inside() and same() then decide by file identity (device + inode) wherever the paths exist, and
# by text, case-folded on case-insensitive volumes, only for parts that don't exist yet. Deletes and moves act on
# the canonical path: the exact one that was checked.

def canon(p, follow_last=False):
    """Absolute, normalized, parent folders' symlinks resolved; the last part left as given (a symlink stays the
    link) unless follow_last."""
    s = str(p)
    if s.startswith("~"):
        s = os.path.expanduser(s)          # only a leading ~; "$NAME" is never expanded: it may be part of a file name
    if not os.path.isabs(s):
        s = os.path.join(os.getcwd(), s)
    s = os.path.normpath(s)
    if s.startswith("//"):
        s = "/" + s.lstrip("/")
    if follow_last or s == "/":
        return Path(os.path.realpath(s))
    head, tail = os.path.split(s)
    return Path(os.path.realpath(head)) / tail


def expand(p):
    """A path from the settings: canonical, with symlinks followed all the way."""
    return canon(p, follow_last=True)


def _ident(path, follow):
    try:
        st = os.stat(str(path)) if follow else os.lstat(str(path))
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


_CASE = {}


def case_insensitive(path):
    """Is the volume holding this path case-insensitive (most macOS volumes are)? Tested once per volume by looking
    up a case-swapped name of an existing folder."""
    a = existing_ancestor(path)
    try:
        dev = os.stat(str(a)).st_dev
    except OSError:
        return IS_MAC
    if dev not in _CASE:
        probe = a
        while probe != probe.parent and probe.name.swapcase() == probe.name:
            probe = probe.parent
        if probe == probe.parent:
            _CASE[dev] = IS_MAC
        else:
            i = _ident(probe, False)
            _CASE[dev] = i is not None and i == _ident(probe.parent / probe.name.swapcase(), False)
    return _CASE[dev]


def _text_inside(p, root):
    ps, rs = str(p), str(root)
    if case_insensitive(root) or case_insensitive(p):
        ps, rs = ps.casefold(), rs.casefold()
    return ps == rs or ps.startswith(rs.rstrip("/") + "/")


def inside(p, root):
    """p is root itself or somewhere under it (pass canonical paths). Where root exists, decided by device + inode:
    p itself by lstat (a symlink is its own thing), every folder above it by stat."""
    p, root = Path(p), Path(root)
    rid = _ident(root, True)
    if rid is None:
        return _text_inside(p, root)
    cur, first = p, True
    while True:
        if _ident(cur, not first) == rid:
            return True
        first = False
        if cur == cur.parent:
            return False
        cur = cur.parent


def same(a, b):
    """The same file or folder (by identity where both exist)."""
    ia, ib = _ident(a, False), _ident(b, False)
    if ia is not None and ib is not None:
        return ia == ib
    return _text_inside(a, b) and _text_inside(b, a)


def in_temp(p):
    return any(inside(p, t) and not same(p, t) for t in TEMP_ROOTS)


def _system_paths():
    out = []
    for r in SYSTEM_ROOTS:
        out.append(Path(r))
        rp = Path(os.path.realpath(r))
        if rp != Path(r):
            out.append(rp)
    return out


def is_system(p):
    if same(p, Path("/")):
        return True
    if in_temp(p):
        return False
    return any(inside(p, r) for r in _system_paths())


def home_protected(p):
    return any(inside(p, HOME / h) for h in HOME_PROTECTED)


def _git_here(ds, fs):
    """A folder listing that is a git repo or worktree (.git inside) or a bare repo (HEAD + objects/ + refs/)."""
    return ".git" in ds or ".git" in fs or ("HEAD" in fs and "objects" in ds and "refs" in ds)


def is_git(p):
    p = Path(p)
    return (p / ".git").exists() or ((p / "HEAD").is_file() and (p / "objects").is_dir() and (p / "refs").is_dir())


def is_mount(p):
    """p is where another drive is mounted (its device differs from its parent folder's)."""
    p = Path(p)
    try:
        if os.path.islink(str(p)) or not os.path.isdir(str(p)):
            return False
        return os.path.ismount(str(p)) or os.lstat(str(p)).st_dev != os.lstat(str(p.parent)).st_dev
    except OSError:
        return False


CLOUD_NAME = re.compile(r"^(Dropbox|OneDrive|Google Drive|Box|iCloud Drive)( .*)?$|^OneDrive ?- ?.+$", re.I)
CLOUD_MARK = re.compile(r"^(user\.)?(com\.dropbox\.|com\.apple\.(icloud|file-?provider))", re.I)
_MARKS = {}


def _marks(path):
    """Extended attribute names on one folder (cached)."""
    key = str(path)
    if key not in _MARKS:
        names = []
        if hasattr(os, "listxattr"):
            try:
                names = os.listxattr(key, follow_symlinks=False)
            except OSError:
                names = []
        elif IS_MAC and shutil.which("xattr"):
            rc, txt = run(["xattr", key], 10)
            names = txt.splitlines() if rc == 0 else []
        _MARKS[key] = names
    return _MARKS[key]


def cloud_synced(path):
    """A folder a cloud service keeps in sync, by its name (Dropbox, "Dropbox (Personal)", "OneDrive - Company",
    Google Drive, Box, iCloud Drive ...) or by the marks sync apps and macOS put on it (com.dropbox.*,
    com.apple.fileprovider*, com.apple.icloud*). Deleting in one deletes the cloud copy too, and a file there may be
    only a placeholder."""
    p = Path(path)
    if CLOUD_NAME.match(p.name):
        return True
    return p.is_dir() and not p.is_symlink() and any(CLOUD_MARK.match(n) for n in _marks(p))


def cloud_reason(q):
    """The cloud-synced folder q is in (q itself or any folder above it), or None."""
    cur = Path(q)
    while cur != cur.parent:
        if inside(cur, HOME / "Library/CloudStorage") or inside(cur, HOME / "Library/Mobile Documents"):
            return cur
        if cloud_synced(cur):
            return cur
        cur = cur.parent
    return None


def cloud_inside(root):
    """A cloud-synced folder somewhere inside root, or None (names on the walk; marks in one `xattr -r` on macOS)."""
    for r, ds, fs in os.walk(str(root), followlinks=False, onerror=lambda e: None):
        for d in ds:
            if CLOUD_NAME.match(d):
                return os.path.join(r, d)
        if hasattr(os, "listxattr"):
            for d in ds:
                if any(CLOUD_MARK.match(n) for n in _marks(os.path.join(r, d))):
                    return os.path.join(r, d)
    if not hasattr(os, "listxattr") and IS_MAC and shutil.which("xattr") and Path(root).is_dir():
        rc, txt = run(["xattr", "-r", str(root)], 120)
        for line in txt.splitlines():
            path, _, name = line.rpartition(": ")
            if path and CLOUD_MARK.match(name.strip()):
                return path
    return None


def cloud_places():
    """Desktop and Documents when iCloud keeps them in sync."""
    out = []
    mirror = HOME / "Library/Mobile Documents/com~apple~CloudDocs"
    for name in ("Desktop", "Documents"):
        f = HOME / name
        if f.is_dir() and ((mirror / name).is_dir() or cloud_synced(f)):
            out.append(expand(f))
    return out


def existing_ancestor(p):
    p = Path(p)
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def mount_point(p):
    p = existing_ancestor(p)
    while not os.path.ismount(str(p)) and p != p.parent:
        p = p.parent
    return p


def free_bytes(p):
    try:
        s = os.statvfs(str(existing_ancestor(p)))
        return s.f_bavail * s.f_frsize, s.f_blocks * s.f_frsize
    except OSError:
        return None, None


def dev_of(p):
    try:
        return os.stat(str(existing_ancestor(p))).st_dev
    except OSError:
        return None


def age_days(ts):
    return (time.time() - ts) / 86400 if ts else None


def walk_stats(root, seen=None, big_mb=None, big=None):
    """One walk: allocated bytes (hard links once, symlinks not followed, never crossing onto another drive), file
    count, newest change time, whether a .git sits anywhere inside, and big files appended to `big`."""
    seen = seen if seen is not None else set()
    tot = n = 0
    newest = 0.0
    has_git = False
    root = str(root)
    try:
        st = os.lstat(root)
    except OSError:
        return dict(bytes=0, files=0, newest=0, has_git=False, unreadable=True)
    if stat.S_ISDIR(st.st_mode) and is_mount(root):
        return dict(bytes=0, files=0, newest=st.st_mtime, has_git=False, unreadable=0, crosses_mount=True)
    if not stat.S_ISDIR(st.st_mode):
        if big is not None and big_mb and st.st_size >= big_mb * 1e6 and stat.S_ISREG(st.st_mode):
            big.append((root, st.st_size, st.st_blocks * 512, st.st_mtime))
        return dict(bytes=st.st_blocks * 512, files=1, newest=st.st_mtime, has_git=False)
    dev = st.st_dev
    newest = st.st_mtime
    unreadable = 0
    crosses_mount = False
    has_cloud = False
    for r, ds, fs in os.walk(root, followlinks=False, onerror=lambda e: None):
        if _git_here(ds, fs):
            has_git = True
        if any(CLOUD_NAME.match(d) for d in ds):
            has_cloud = True
        keep = []
        for d in ds:
            try:
                if os.lstat(os.path.join(r, d)).st_dev == dev:
                    keep.append(d)
                else:
                    crosses_mount = True
            except OSError:
                unreadable += 1
        ds[:] = keep
        for f in fs:
            fp = os.path.join(r, f)
            try:
                s = os.lstat(fp)
            except OSError:
                unreadable += 1
                continue
            if s.st_nlink > 1:
                k = (s.st_dev, s.st_ino)
                if k in seen:
                    continue
                seen.add(k)
            tot += s.st_blocks * 512
            n += 1
            newest = max(newest, s.st_mtime)
            if big is not None and big_mb and s.st_size >= big_mb * 1e6 and stat.S_ISREG(s.st_mode):
                big.append((fp, s.st_size, s.st_blocks * 512, s.st_mtime))
    return dict(bytes=tot, files=n, newest=newest, has_git=has_git, unreadable=unreadable, crosses_mount=crosses_mount,
                has_cloud=has_cloud)


# ---------------------------------------------------------------- settings

def config_path():
    if os.environ.get("MAKE_ROOM_CONFIG"):
        return Path(os.path.expanduser(os.environ["MAKE_ROOM_CONFIG"]))
    base = os.environ.get("XDG_CONFIG_HOME") or str(HOME / ".config")
    return Path(base) / "make-room" / "config.json"


_TM_NAMES = None


def time_machine_names():
    """Names of Time Machine destinations (macOS), so they count as backup drives without being listed."""
    global _TM_NAMES
    if _TM_NAMES is None:
        _TM_NAMES = []
        if IS_MAC and shutil.which("tmutil"):
            rc, txt = run(["tmutil", "destinationinfo"], 15)
            if rc == 0:
                _TM_NAMES = [m.strip() for m in re.findall(r"^Name\s*:\s*(.+)$", txt, re.M)]
    return _TM_NAMES


PATH_LISTS = ("scan", "caches", "never_touch")
NUMBERS = ("recent_days", "old_after_days", "large_file_mb", "snapshot_backup_max_hours")


def _config_errors(raw):
    """Plain-words problems with a settings file, or []."""
    errs = []

    def is_path(x):
        return isinstance(x, str) and x.strip() != "" and (x.startswith("~") or x.startswith("/"))

    for k in PATH_LISTS + ("backup_drives", "hold_if_running"):
        if k in raw and not (isinstance(raw[k], list) and all(isinstance(x, str) for x in raw[k])):
            errs.append(f"'{k}' must be a list of text entries, like [\"~/Downloads\"]")
    for k in PATH_LISTS:
        if isinstance(raw.get(k), list):
            for x in raw[k]:
                if isinstance(x, str) and not is_path(x):
                    errs.append(f"'{k}': \"{x}\" is a relative path; start it with ~/ or / so it means the same "
                                f"folder wherever this runs")
    if isinstance(raw.get("backup_drives"), list):
        for x in raw["backup_drives"]:
            if isinstance(x, str) and "/" in x and not is_path(x):
                errs.append(f"'backup_drives': \"{x}\" is a relative path; give a drive name or a path starting with / or ~/")
    if "archive_destinations" in raw:
        ad = raw["archive_destinations"]
        if not isinstance(ad, list):
            errs.append("'archive_destinations' must be a list of {\"name\": ..., \"path\": ...} entries")
        else:
            for d in ad:
                if not (isinstance(d, dict) and is_path(d.get("path")) and isinstance(d.get("name", ""), str)):
                    errs.append(f"'archive_destinations': {json.dumps(d)} needs a text 'name' and a 'path' starting "
                                f"with / or ~/")
    for k in NUMBERS:
        if k in raw and (isinstance(raw[k], bool) or not isinstance(raw[k], (int, float)) or raw[k] < 0):
            errs.append(f"'{k}' must be a number, 0 or more")
    if "target_free_gb" in raw and raw["target_free_gb"] is not None and (
            isinstance(raw["target_free_gb"], bool) or not isinstance(raw["target_free_gb"], (int, float))):
        errs.append("'target_free_gb' must be a number or null")
    if "leave_note" in raw and not isinstance(raw["leave_note"], bool):
        errs.append("'leave_note' must be true or false")
    return errs


def load_config():
    path = config_path()
    raw, source, warnings = {}, "built-in defaults (no settings file yet)", []
    if path.exists():
        try:
            raw = json.loads(path.read_text())
            source = str(path)
        except (OSError, ValueError) as e:
            raise SystemExit(f"Settings file {path} can't be read: {e}. Fix it or move it aside.")
        if not isinstance(raw, dict):
            raise SystemExit(f"Settings file {path} must hold one {{...}} object of settings. Nothing was done.")
        errs = _config_errors(raw)
        if errs:
            raise SystemExit(f"Settings file {path} has problems, so nothing was done:\n  - " + "\n  - ".join(errs))
    for k in raw:
        if k not in DEFAULTS and not k.startswith("_"):
            warnings.append(f"unknown setting '{k}' ignored")
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    cfg["_source"], cfg["_path"], cfg["_exists"] = source, str(path), path.exists()

    cloud = cloud_places()

    def synced(p):
        return any(inside(p, c) for c in cloud) or cloud_reason(p) is not None

    def roots(key):
        out = []
        for s in cfg[key]:
            p = expand(s)
            if (same(p, HOME) or inside(HOME, p) or same(p, HOME / "Library") or is_system(p)
                    or any(inside(r, p) for r in _system_paths()) or home_protected(p)):
                warnings.append(f"{key}: '{s}' skipped: too broad or protected (home, a system folder, or a "
                                f"secret folder)")
                continue
            if synced(p):
                cloud.append(p)
                warnings.append(f"{key}: '{s}' skipped: cloud-synced (deleting there deletes the cloud copy)")
                continue
            out.append(p)
        return out

    cfg["scan_paths"] = roots("scan")
    cfg["cache_paths"] = roots("caches")
    cfg["never_paths"] = [expand(s) for s in cfg["never_touch"]]
    cfg["backup_entries"] = list(cfg["backup_drives"]) + [n for n in time_machine_names() if n not in cfg["backup_drives"]]
    dests = []
    for d in cfg["archive_destinations"]:
        dests.append(dict(name=d.get("name") or Path(d["path"]).name, path=expand(d["path"])))
    cfg["dests"] = dests
    cfg["cloud_paths"] = cloud
    cfg["_warnings"] = warnings
    return cfg


def on_backup(p, cfg):
    """Which backup-drive entry this path falls on, or None."""
    p = Path(p)
    mp = mount_point(p)
    for b in cfg["backup_entries"]:
        if "/" in str(b) or str(b).startswith("~"):
            bp = expand(b)
            if inside(p, bp) or same(mp, bp):
                return str(b)
        elif mp != Path("/") and mp.name.casefold() == str(b).casefold():
            return str(b)
    if mp != Path("/") and (mp / "Backups.backupdb").exists():
        return f"{mp} (holds a Time Machine backup)"
    return None


# ---------------------------------------------------------------- the safety check every write goes through
#
# Reason codes, so callers never match on message text. CONTAINS / GIT / MOUNT / UNREADABLE mean "a folder that
# must be kept as a whole": scan lists those as KEEP; everything else is not looked at.

KEEP_CODES = {"CONTAINS", "GIT", "MOUNT", "UNREADABLE"}


def _inside_protected(q, cfg):
    """(code, why) when q sits INSIDE a protected place, or None."""
    if is_system(q):
        return "SYSTEM", "a system folder: never touched"
    if same(q, HOME):
        return "HOME", "your home folder itself: never touched"
    if home_protected(q):
        return "PROTECTED", "a secret, keychain or cloud-synced folder: never touched"
    for c in cfg["cloud_paths"]:
        if inside(q, c):
            return "CLOUD", f"inside a cloud-synced folder ({c}): deleting there deletes the cloud copy too"
    c = cloud_reason(q)
    if c is not None:
        return "CLOUD", f"in a cloud-synced folder ({c}): deleting there deletes the cloud copy too"
    for n in cfg["never_paths"]:
        if inside(q, n):
            return "NEVER", f"inside never_touch ({n})"
    b = on_backup(q, cfg)
    if b:
        return "BACKUP", f"on a backup drive ({b}): never touched"
    for d in cfg["dests"]:
        if inside(q, d["path"]):
            return "ARCHIVE", f"inside archive destination '{d['name']}': archive copies are deleted by you, by hand"
    return None


def _contains_protected(q, cfg):
    """(code, why) when a protected place sits INSIDE q, or None. Deleting a folder deletes everything under it, so
    a folder that holds a protected place is as protected as the place itself."""
    places = [(HOME, "your home folder")]
    places += [(HOME / h, "a secret, keychain or cloud-synced folder") for h in HOME_PROTECTED]
    places += [(c, "a cloud-synced folder") for c in cfg["cloud_paths"]]
    places += [(n, "never_touch") for n in cfg["never_paths"]]
    places += [(d["path"], f"archive destination '{d['name']}'") for d in cfg["dests"]]
    places += [(expand(b), "a backup drive") for b in cfg["backup_entries"] if "/" in str(b) or str(b).startswith("~")]
    places += [(r, "a scan or cache folder from the settings") for r in cfg["scan_paths"] + cfg["cache_paths"]]
    places += [(r, "a system folder") for r in _system_paths()]
    for place, label in places:
        if inside(place, q) and not same(place, q):
            return "CONTAINS", f"contains {label} ({place}): deleting or moving this would take it too"
    return None


def tree_hazards(root):
    """Walk a folder about to be deleted or moved: (code, why) for a git repo or worktree anywhere inside, a mounted
    drive inside (a delete would reach onto it), or parts that can't be read (a delete would stop halfway)."""
    try:
        dev = os.lstat(str(root)).st_dev
    except OSError as e:
        return "UNREADABLE", f"unreadable: {e.strerror}"
    errors = []
    for r, ds, fs in os.walk(str(root), followlinks=False, onerror=errors.append):
        if _git_here(ds, fs):
            return "GIT", f"holds a git repo or worktree ({r}): remove it with git (git keeps a record of worktrees)"
        for d in ds:
            dp = os.path.join(r, d)
            try:
                st = os.lstat(dp)
            except OSError:
                errors.append(dp)
                continue
            if stat.S_ISDIR(st.st_mode) and (st.st_dev != dev or os.path.ismount(dp)):
                return "MOUNT", f"another drive is mounted inside it ({dp}): never deleted through"
    if errors:
        return "UNREADABLE", f"{len(errors)} part(s) inside can't be read, so a delete could stop halfway"
    c = cloud_inside(root)
    if c:
        return "CONTAINS", f"contains a cloud-synced folder ({c}): deleting or moving this would take it too"
    return None


def check_target(path, cfg, action, deep=True):
    """(ok, code, why, canonical_path) for deleting or moving this path. Callers act on canonical_path, the exact
    path checked. Refused when it, or the place a symlink points to, is inside a protected place or holds one; when
    it is a mounted drive; and (deep) when a git repo, a mounted drive or an unreadable part is inside it."""
    p = canon(path)
    if not os.path.lexists(str(p)):
        return False, "MISSING", "doesn't exist", p
    rp = canon(p, follow_last=True)
    forms = [p] if rp == p else [p, rp]
    for q in forms:
        r = _inside_protected(q, cfg)
        if r:
            return False, r[0], r[1] + ("" if q is p else f" (it's a link to {rp})"), p
    for q in forms:
        r = _contains_protected(q, cfg)
        if r:
            return False, r[0], r[1] if q is p else f"a link to {rp}, which " + r[1], p
    if is_mount(p):
        return False, "MOUNT", "a mounted drive itself: never deleted or moved", p
    roots = cfg["scan_paths"] + cfg["cache_paths"]
    if any(same(p, r) for r in roots):
        return False, "ROOT", "a whole scan or cache folder: name what's inside it instead", p
    if not any(inside(p, r) for r in roots):
        return False, "OUTSIDE", "not inside a scan or cache folder from the settings", p
    if action == "move" and os.path.islink(str(p)):
        return False, "SYMLINK", "a symlink: move what it points to, or delete the link", p
    if os.path.isdir(str(p)) and not os.path.islink(str(p)):
        if is_git(p):
            return False, "GIT", "holds a git repo or worktree: remove it with git (git keeps a record of worktrees)", p
        if deep:
            hz = tree_hazards(p)
            if hz:
                return False, hz[0], hz[1], p
    return True, "OK", "ok", p


# ---------------------------------------------------------------- state

def snapshots_info():
    if not (IS_MAC and shutil.which("tmutil")):
        return None
    rc, txt = run(["tmutil", "listlocalsnapshots", "/"], 30)
    names = [l.strip() for l in txt.splitlines() if l.strip().startswith("com.apple.")]
    tm = [n for n in names if n.startswith("com.apple.TimeMachine.")]
    return dict(time_machine=tm, other=[n for n in names if n not in tm], error=None if rc == 0 else txt[:200])


def last_backup():
    """Last Time Machine backup time, from its own record, which an unplugged drive doesn't hide."""
    out = dict(when=None, age_h=None, note="")
    if not IS_MAC:
        return out
    try:
        with open("/Library/Preferences/com.apple.TimeMachine.plist", "rb") as f:
            pl = plistlib.load(f)
        dates = [x for d in pl.get("Destinations", []) for x in d.get("SnapshotDates", [])]
        if dates:
            last = max(dates).replace(tzinfo=datetime.timezone.utc)
            out["when"] = last.astimezone().strftime("%Y-%m-%d %H:%M %Z")
            out["age_h"] = round((datetime.datetime.now(datetime.timezone.utc) - last).total_seconds() / 3600, 1)
    except Exception as e:  # noqa: BLE001
        out["note"] = f"Time Machine's record unreadable ({type(e).__name__})"
    if out["when"] is None and shutil.which("tmutil"):
        rc, txt = run(["tmutil", "latestbackup"], 20)
        m = re.search(r"(\d{4}-\d{2}-\d{2}-\d{6})", txt or "")
        if rc == 0 and m:
            t = datetime.datetime.strptime(m.group(1), "%Y-%m-%d-%H%M%S")
            out["when"] = t.strftime("%Y-%m-%d %H:%M")
            out["age_h"] = round((datetime.datetime.now() - t).total_seconds() / 3600, 1)
        elif not out["note"]:
            out["note"] = "no backup record found (no Time Machine, or the drive is unplugged)"
    return out


def dest_status(d, cfg):
    p = d["path"]
    anc = existing_ancestor(p)
    r = dict(name=d["name"], path=str(p), usable=False)
    b = on_backup(p, cfg)
    if b:
        r["why"] = f"REFUSED: on a backup drive ({b})"
        return r
    if is_system(p) or home_protected(p):
        r["why"] = "REFUSED: a system or protected folder"
        return r
    if any(inside(p, c) for c in cfg["cloud_paths"]) or any(inside(p, n) for n in cfg["never_paths"]):
        r["why"] = "REFUSED: inside a cloud-synced or never-touch folder"
        return r
    bare = {Path("/Volumes"), Path("/media"), Path("/mnt"), Path("/run/media")}
    if anc in bare or anc.parent in {Path("/media"), Path("/run/media")} and not os.path.ismount(str(anc)):
        r["why"] = "not connected (the drive isn't plugged in)"
        return r
    free, total = free_bytes(p)
    r["free_gb"] = round(free / GB, 1) if free is not None else None
    r["same_disk_as_home"] = dev_of(p) == dev_of(HOME)
    r["usable"] = True
    r["why"] = ("connected" + (", but on the SAME disk as your home folder: moving there frees nothing"
                               if r["same_disk_as_home"] else ""))
    return r


def state(cfg):
    r = {}
    free, total = free_bytes("/")
    r["free_gb"], r["size_gb"] = round(free / GB, 1), round(total / GB, 1)
    if dev_of(HOME) != dev_of("/"):
        hf, ht = free_bytes(HOME)
        r["home_disk_free_gb"] = round(hf / GB, 1)
    r["target_free_gb"] = cfg["target_free_gb"]
    trash = HOME / ".Trash" if IS_MAC else HOME / ".local/share/Trash"
    r["trash_gb"], r["trash_note"] = None, ""
    if not trash.exists():
        r["trash_note"] = "no Trash folder found"
    else:
        try:
            os.listdir(str(trash))
            r["trash_gb"] = round(walk_stats(trash)["bytes"] / GB, 2)
        except OSError:
            r["trash_note"] = ("unreadable (macOS needs Full Disk Access for the terminal)" if IS_MAC else "unreadable")
    snaps = snapshots_info()
    if snaps is not None:
        lb = last_backup()
        r["snapshots"] = len(snaps["time_machine"])
        r["snapshot_range"] = [snaps["time_machine"][0], snaps["time_machine"][-1]] if snaps["time_machine"] else []
        r["system_snapshots_kept"] = len(snaps["other"])
        r["last_backup"] = lb
        mx = cfg["snapshot_backup_max_hours"]
        r["snapshots_offerable"] = bool(snaps["time_machine"] and lb["age_h"] is not None and lb["age_h"] <= mx)
        r["snapshot_reason"] = ("no local snapshots" if not snaps["time_machine"] else
                                "last backup unknown: the snapshots may be the only restore point" if lb["age_h"] is None else
                                f"last backup {lb['age_h']} h ago" + ("" if lb["age_h"] <= mx else
                                f", older than {mx} h: the snapshots are the only restore point since then"))
    busy = []
    if cfg["hold_if_running"]:
        if shutil.which("pgrep"):
            for name in cfg["hold_if_running"]:
                rc, _ = run(["pgrep", "-x", name], 10)
                if rc == 0:
                    busy.append(name)
        else:
            busy.append("(pgrep missing: can't tell what's running, so HOLD)")
    r["busy"] = busy
    r["archive_destinations"] = [dest_status(d, cfg) for d in cfg["dests"]]
    r["backup_drives"] = cfg["backup_entries"]
    r["cloud_synced"] = [str(c) for c in cfg["cloud_paths"]]
    r["hold"] = [f"{b} is running" for b in busy]
    return r


def print_state(r, cfg):
    tgt = r["target_free_gb"]
    print(f"FREE: {r['free_gb']} GB of {r['size_gb']} GB"
          + (f"  (target {tgt} GB: {'short by ' + str(round(tgt - r['free_gb'], 1)) + ' GB' if r['free_gb'] < tgt else 'met'})" if tgt else ""))
    if "home_disk_free_gb" in r:
        print(f"home folder's disk: {r['home_disk_free_gb']} GB free")
    print("Trash: " + (f"{r['trash_gb']} GB (emptying it is your call; moving files to the Trash frees nothing)"
                       if r["trash_gb"] is not None else r["trash_note"]))
    if "snapshots" in r:
        lb = r["last_backup"]
        print(f"local Time Machine snapshots: {r['snapshots']} {r['snapshot_range']} (+{r['system_snapshots_kept']} macOS ones, always kept)")
        print(f"last backup: {lb['when'] or 'unknown'}" + (f" ({lb['age_h']} h ago)" if lb["age_h"] is not None else "")
              + (f"; {lb['note']}" if lb["note"] else ""))
        print(f"snapshots may be offered: {r['snapshots_offerable']} ({r['snapshot_reason']})")
    else:
        print("snapshots: not macOS, skipped")
    print("backup drives (never used as storage): " + (", ".join(r["backup_drives"]) or "none set"))
    print("cloud-synced folders (never touched): " + (", ".join(r["cloud_synced"]) or "none found"))
    if r["archive_destinations"]:
        for d in r["archive_destinations"]:
            print(f"archive '{d['name']}' {d['path']}: {d['why']}" + (f", {d['free_gb']} GB free" if d.get("free_gb") is not None else ""))
    else:
        print("archive destinations: none set (report and suggest only; nothing can be moved)")
    for w in cfg["_warnings"]:
        print("settings warning:", w)
    print("VERDICT:", ("HOLD, do not clear now: " + "; ".join(r["hold"])) if r["hold"] else "clear to measure and list")


# ---------------------------------------------------------------- scan

def child_verdict(path, st, cfg, archive_ok):
    days = age_days(st["newest"])
    name = Path(path).name.lower()
    if st["has_git"]:
        return "KEEP", "holds a git repo or worktree: remove it with git, not here"
    if days is not None and days < cfg["recent_days"]:
        return "KEEP", f"changed {days:.1f} days ago (under {cfg['recent_days']})"
    if name.endswith(INSTALLER_EXT):
        return "DELETE?", f"an installer or download archive, untouched {days:.0f} days; usually re-downloadable (check it isn't your only copy)"
    if days is not None and days >= cfg["old_after_days"]:
        if archive_ok:
            return "MOVE?", f"untouched {days:.0f} days: move to {archive_ok}"
        return "OLD", f"untouched {days:.0f} days: no archive drive set up, so delete or keep (your call)"
    return "KEEP", f"used {days:.0f} days ago (under {cfg['old_after_days']})"


def _scan_child(c, cfg, seen, big, archive_ok, cache):
    """One row for a scan or cache folder's child, through the same safety check a delete uses. Returns
    ("row", dict) or ("skipped", dict)."""
    ok, code, why, cp = check_target(c, cfg, "delete", deep=False)
    if not ok and code not in KEEP_CODES:
        return "skipped", dict(path=str(cp), why=why, code=code)
    if not ok and code == "MOUNT":
        return "row", dict(path=str(cp), bytes=0, files=0, verdict="KEEP", why=why, code=code, last_change_days=None)
    st = walk_stats(cp, seen, None if cache else cfg["large_file_mb"], None if cache else big)
    days = age_days(st["newest"])
    if not ok:
        v = "KEEP"
    elif st.get("crosses_mount"):
        v, why, code = "KEEP", "another drive is mounted inside it", "MOUNT"
    elif st.get("has_cloud"):
        v, why, code = "KEEP", "contains a cloud-synced folder", "CONTAINS"
    elif st.get("unreadable"):
        v, why, code = "KEEP", f"{st['unreadable']} part(s) inside can't be read", "UNREADABLE"
    elif cache:
        v, why = (("KEEP", "changed in the last hour: in use") if days is not None and days < 1 / 24 else
                  ("CLEAR?", "a cache: it refills itself; clear it with its app closed"))
    else:
        v, why = child_verdict(cp, st, cfg, archive_ok)
    return "row", dict(path=str(cp), bytes=st["bytes"], files=st["files"], verdict=v, why=why, code=code,
                       last_change_days=round(days, 1) if days is not None else None)


def scan(cfg):
    usable = [d for d in (dest_status(x, cfg) for x in cfg["dests"]) if d["usable"] and not d["same_disk_as_home"]]
    archive_ok = usable[0]["name"] if usable else None
    seen, big = set(), []
    res = dict(scan=[], caches=[], big_files=[], skipped=[], archive=archive_ok)
    for group, roots, cache in (("scan", cfg["scan_paths"], False), ("caches", cfg["cache_paths"], True)):
        for root in roots:
            if not root.is_dir():
                if not cache:
                    res["skipped"].append(dict(path=str(root), why="missing"))
                continue
            try:
                kids = sorted(root.iterdir())
            except OSError as e:
                res["skipped"].append(dict(path=str(root), why=f"unreadable: {e.strerror}"))
                continue
            for c in kids:
                if c.name in SKIP_NAMES:
                    continue
                kind, row = _scan_child(c, cfg, seen, big, archive_ok, cache)
                res[group if kind == "row" else "skipped"].append(row)
    by_key = {}
    for fp, size, alloc, mt in big:
        by_key.setdefault((size, Path(fp).name), []).append(fp)
    for fp, size, alloc, mt in sorted(big, key=lambda x: -x[2]):
        others = [x for x in by_key[(size, Path(fp).name)] if x != fp]
        res["big_files"].append(dict(path=fp, bytes=alloc, size=size, last_change_days=round(age_days(mt), 1),
                                     same_size_and_name_elsewhere=others[:3]))
    tot = {}
    for row in res["scan"] + res["caches"]:
        tot[row["verdict"]] = tot.get(row["verdict"], 0) + row["bytes"]
    res["subtotals_bytes"] = tot
    return res


def print_scan(res, top=25):
    def line(r):
        print(f"  {r['bytes'] / GB:8.2f} GB  [{r['verdict']}] {r['path']}  ({r['why']})")
    print("Sizes are allocated bytes, hard links once: an UPPER BOUND (a clone shares blocks, so it may free less).")
    print(f"archive destination usable now: {res['archive'] or 'none (suggestions only)'}")
    print("\nSCAN FOLDERS (largest first):")
    for r in sorted(res["scan"], key=lambda x: -x["bytes"])[:top]:
        line(r)
    print("\nCACHES (largest first):")
    for r in sorted(res["caches"], key=lambda x: -x["bytes"])[:top]:
        line(r)
    print("\nBIG FILES (inside the scan folders):")
    for r in res["big_files"][:top]:
        dup = f"  same name and size also at: {', '.join(r['same_size_and_name_elsewhere'])}" if r["same_size_and_name_elsewhere"] else ""
        sparse = f"  (looks {gbs(r['size'])}: sparse or compressed)" if r["size"] > 2 * r["bytes"] + 1e8 else ""
        print(f"  {r['bytes'] / GB:8.2f} GB  {r['path']}  (untouched {r['last_change_days']} days){sparse}{dup}")
    if res["skipped"]:
        print("\nNOT LOOKED AT, and why:")
        for s in res["skipped"][:top]:
            print(f"  {s['path']}: {s['why']}")
    print("\nSUBTOTALS: " + ", ".join(f"{k} up to {gbs(v)}" for k, v in sorted(res["subtotals_bytes"].items())))


# ---------------------------------------------------------------- copy, verify, compare

def _nocache(fd):
    if IS_MAC:
        import fcntl
        try:
            fcntl.fcntl(fd, F_NOCACHE, 1)
            return "cache off"
        except OSError:
            return "cache on"
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            return "cache dropped (advisory)"
        except OSError:
            pass
    return "cache on"


def cmp_files(a, b, limit=None, chunk=8 * 1024 * 1024):
    """Byte-for-byte compare, cache off on both sides where the OS allows. limit = only the first and last `limit`
    bytes (a sample, never proof). Returns (match, sha256 of b's bytes read, bytes read, cache mode)."""
    size = os.path.getsize(a)
    if os.path.getsize(b) != size:
        return False, None, 0, ""
    fa, fb = os.open(a, os.O_RDONLY), os.open(b, os.O_RDONLY)
    h, read = hashlib.sha256(), 0
    try:
        _nocache(fa)
        mode = _nocache(fb)
        spans = [(0, size)] if not limit or size <= 2 * limit else [(0, limit), (size - limit, size)]
        for lo, hi in spans:
            pos = lo
            while pos < hi:
                n = min(chunk, hi - pos)
                da, db = os.pread(fa, n, pos), os.pread(fb, n, pos)
                if da != db:
                    return False, None, read, mode
                if not da:
                    break
                h.update(db)
                pos += len(da)
                read += len(da)
        return True, h.hexdigest(), read, mode
    finally:
        os.close(fa)
        os.close(fb)


def copy_file(src, dst, chunk=8 * 1024 * 1024):
    with open(src, "rb") as fi, open(dst, "xb") as fo:
        while True:
            buf = fi.read(chunk)
            if not buf:
                break
            fo.write(buf)
        fo.flush()
        if IS_MAC:
            import fcntl
            try:
                fcntl.fcntl(fo.fileno(), F_FULLFSYNC)
            except OSError:
                os.fsync(fo.fileno())
        else:
            os.fsync(fo.fileno())
    shutil.copystat(src, dst, follow_symlinks=False)


def flush_file(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        if IS_MAC:
            import fcntl
            try:
                fcntl.fcntl(fd, F_FULLFSYNC)
                return
            except OSError:
                pass
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_tree(src, dst):
    """Copy src to dst (which must not exist yet) and flush every file to the drive itself. macOS: `ditto`, which keeps
    Finder tags, extended attributes, resource forks and ACLs. Elsewhere: a plain copy plus copystat, which on Linux
    also copies extended attributes where allowed. Returns how it copied."""
    pairs = file_pairs(src, dst)          # refuses special files before anything is written
    if IS_MAC and shutil.which("ditto"):
        p = subprocess.run(["ditto", str(src), str(dst)], capture_output=True, text=True)
        if p.returncode != 0:
            raise OSError(f"ditto failed: {p.stderr.strip()[:200]}")
        for kind, a, b in pairs:
            if kind == "file":
                flush_file(str(b))
        return "ditto: Finder tags and extended attributes kept"
    for kind, a, b in pairs:
        if kind == "dir":
            b.mkdir(parents=True, exist_ok=True)
        elif kind == "link":
            b.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(str(a)), str(b))
        else:
            b.parent.mkdir(parents=True, exist_ok=True)
            copy_file(str(a), str(b))
    for kind, a, b in reversed(pairs):
        if kind == "dir":
            shutil.copystat(str(a), str(b))
    return ("plain copy: times, permissions and extended attributes (where allowed) kept"
            if hasattr(os, "listxattr") else "plain copy: times and permissions kept, extended attributes NOT copied")


def file_pairs(src, dst):
    """(kind, src, dst) for every entry under src mirrored at dst. Refuses special files."""
    src, dst = Path(src), Path(dst)
    if not src.is_dir() or src.is_symlink():
        return [("link" if src.is_symlink() else "file", src, dst)]
    out = [("dir", src, dst)]
    for r, ds, fs in os.walk(str(src), followlinks=False):
        rel = Path(r).relative_to(src)
        for d in ds:
            p = Path(r) / d
            out.append(("link" if p.is_symlink() else "dir", p, dst / rel / d))
        for f in fs:
            p = Path(r) / f
            m = os.lstat(str(p)).st_mode
            if stat.S_ISLNK(m):
                out.append(("link", p, dst / rel / f))
            elif stat.S_ISREG(m):
                out.append(("file", p, dst / rel / f))
            else:
                raise ValueError(f"special file (socket/pipe/device) at {p}: not moved")
    return out


def verify_tree(src, dst, sample_mb=0):
    rows = []
    try:
        pairs = file_pairs(src, dst)
    except ValueError as e:
        return [dict(file=str(src), status=f"REFUSED: {e}")]
    for kind, a, b in pairs:
        if kind == "dir":
            if not b.is_dir():
                rows.append(dict(file=str(a), status="MISSING folder in the copy"))
            continue
        if kind == "link":
            ok = b.is_symlink() and os.readlink(str(a)) == os.readlink(str(b))
            rows.append(dict(file=str(a), status="PROVEN (same link)" if ok else "MISMATCH (link)"))
            continue
        if not b.is_file():
            rows.append(dict(file=str(a), status="MISSING in the copy"))
            continue
        lim = sample_mb * 1024 * 1024 if sample_mb else None
        try:
            ok, sha, rd, mode = cmp_files(str(a), str(b), lim)
        except OSError as e:
            rows.append(dict(file=str(a), status=f"READ ERROR: {e}"))
            continue
        size = os.path.getsize(str(a))
        if ok and rd == size:
            st = f"PROVEN byte for byte (whole file, {mode})"
        elif ok:
            st = f"SAMPLE MATCH ONLY (first+last {sample_mb} MB): not proof"
        else:
            st = "MISMATCH" if os.path.getsize(str(b)) == size else "SIZE DIFFERS"
        rows.append(dict(file=str(a), copy=str(b), bytes=size, status=st, sha256=sha,
                         read_back_at=datetime.datetime.now().isoformat(timespec="seconds")))
    return rows


def all_proven(rows):
    return bool(rows) and all(r["status"].startswith("PROVEN") for r in rows)


# ---------------------------------------------------------------- move / delete / snapshots

def _remove(p):
    """Remove make-room's own partial copy."""
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(str(p), ignore_errors=True)
    elif os.path.lexists(str(p)):
        p.unlink()


def resolve_dest(to, cfg):
    for d in cfg["dests"]:
        if d["name"].lower() == str(to).lower():
            return d
    p = expand(to)
    for d in cfg["dests"]:
        if inside(p, d["path"]):
            return dict(name=d["name"], path=p)
    return None


def listing(root):
    """What a file or folder holds right now: {relative path: (kind, size, mtime_ns, inode)}."""
    root = Path(root)
    out = {}

    def one(p, rel):
        st = os.lstat(str(p))
        kind = "link" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "file"
        out[rel] = (kind, st.st_size if kind == "file" else 0, st.st_mtime_ns if kind != "dir" else 0, st.st_ino)

    one(root, ".")
    if root.is_dir() and not root.is_symlink():
        for r, ds, fs in os.walk(str(root), followlinks=False):
            for n in ds + fs:
                p = Path(r) / n
                one(p, str(p.relative_to(root)))
    return out


def listing_changes(before, after):
    added = sorted(set(after) - set(before))
    gone = sorted(set(before) - set(after))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    return [f"new: {x}" for x in added] + [f"gone: {x}" for x in gone] + [f"changed: {x}" for x in changed]


def do_move(path, to, cfg, confirmed, allow_same_disk=False):
    ok, code, why, src = check_target(path, cfg, "move")
    if not ok:
        return f"REFUSED {src}: {why}", 2
    d = resolve_dest(to, cfg)
    if not d:
        names = ", ".join(x["name"] for x in cfg["dests"]) or "none set"
        return f"REFUSED: '{to}' isn't an archive destination in the settings (have: {names})", 2
    ds = dest_status(d, cfg)
    if not ds["usable"]:
        return f"REFUSED: destination '{d['name']}' {ds['why']}", 2
    if dev_of(d["path"]) == os.lstat(str(src)).st_dev and not allow_same_disk:
        return f"REFUSED: '{d['name']}' is on the same disk as {src}: moving there frees nothing", 2
    target = Path(d["path"]) / src.name
    if inside(expand(d["path"]), canon(src, follow_last=True)):
        return "REFUSED: the destination is inside what you're moving", 2
    if os.path.lexists(str(target)):
        return f"REFUSED: {target} already exists (nothing is overwritten)", 2
    size = walk_stats(src)["bytes"]
    free, _ = free_bytes(d["path"])
    need = int(size * 1.02) + 256 * 1024 * 1024
    if free is not None and free < need:
        return f"REFUSED: '{d['name']}' has {gbs(free)} free, needs about {gbs(need)}", 2
    if not confirmed:
        return (f"WOULD MOVE {src} ({gbs(size)}) -> {target}: copy, read every byte back from the drive and compare, "
                f"then delete the original. Re-run with --confirmed after the user's yes."), 0
    Path(d["path"]).mkdir(parents=True, exist_ok=True)
    before_list = listing(src)
    partial = target.with_name(f".{target.name}.make-room-partial-{os.getpid()}")
    try:
        how = copy_tree(src, partial)
    except (OSError, ValueError) as e:
        _remove(partial)
        return f"FAILED copying {src}: {e}. The original is untouched; the partial copy was removed.", 1
    rows = verify_tree(src, partial)
    if not all_proven(rows):
        bad = [r for r in rows if not r["status"].startswith("PROVEN")][:5]
        _remove(partial)
        return ("NOT MOVED: the copy didn't match the original, so the original stays and the bad copy was removed. "
                "The drive may be corrupting writes. " + "; ".join(f"{r['file']}: {r['status']}" for r in bad)), 1
    os.rename(str(partial), str(target))
    files = sum(1 for r in rows if "bytes" in r)
    try:
        diff = listing_changes(before_list, listing(src))
    except OSError as e:
        diff = [f"can't re-read the original: {e}"]
    if diff:
        return (f"NOT DELETED: the original changed while it was being copied ({len(diff)} change(s): "
                f"{'; '.join(diff[:5])}). Both copies are kept: the original at {src}, and the copy (as it was "
                f"before the change) at {target}. Check them, then move again or delete one by hand."), 1
    before = free_bytes(src)[0]
    try:
        if src.is_dir() and not src.is_symlink():
            shutil.rmtree(str(src))
        else:
            src.unlink()
    except OSError as e:
        return (f"COPIED BUT NOT FULLY DELETED: the verified copy is safe at {target}, but deleting the original "
                f"stopped at {getattr(e, 'filename', None) or src}: {e.strerror or e}. Part of the original may "
                f"remain; nothing in the copy is missing."), 1
    note = ""
    if cfg["leave_note"]:
        n = src.with_name(src.name + ".moved.txt")
        if not n.exists():
            n.write_text(f"Moved by make-room on {datetime.datetime.now().isoformat(timespec='seconds')}\n"
                         f"to: {target}\n{files} file(s), {size} allocated bytes, every file read back from the drive "
                         f"and compared byte for byte before this copy was deleted.\n")
            note = f"; note left at {n}"
    after = free_bytes(src)[0]
    return (f"MOVED {src} -> {target}: {files} file(s) proven byte for byte ({how}), original deleted{note}. "
            f"Free here went {gbs(before)} -> {gbs(after)} (APFS can take minutes to show it all)."), 0


def do_delete(paths, cfg, confirmed):
    rc, freed, todo = 0, 0, []
    for path in paths:
        ok, code, why, p = check_target(path, cfg, "delete")
        if not ok:
            print(f"REFUSED {p}: {why}")
            rc = 2
        else:
            todo.append(p)
    if rc and confirmed:
        print("Nothing deleted: the list had a refused path, so it no longer matches what was approved. "
              "Take it off and ask again.")
        return rc
    done, failed = 0, 0
    for p in todo:
        size = walk_stats(p)["bytes"] if not p.is_symlink() else 0
        if not confirmed:
            print(f"WOULD DELETE {p} (up to {gbs(size)})")
            continue
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(str(p))
            else:
                p.unlink()
        except OSError as e:
            failed += 1
            rc = 1
            where = getattr(e, "filename", None) or p
            print(f"FAILED {p}: stopped at {where}: {e.strerror or e} (locked or in use?); "
                  + ("part of it may already be gone" if p.is_dir() else "it is still there"))
            continue
        done += 1
        freed += size
        print(f"DELETED {p} (up to {gbs(size)})")
    if confirmed:
        print(f"{done} deleted, {failed} failed; up to {gbs(freed)} freed. Measure free space before and after for "
              f"the real number")
    elif rc == 0:
        print("Nothing deleted. Re-run with --confirmed after the user's yes.")
    return rc


def do_snapshots(cfg, delete, confirmed):
    snaps = snapshots_info()
    if snaps is None:
        print("Local snapshots are a macOS Time Machine feature; nothing to do here.")
        return 0
    lb = last_backup()
    mx = cfg["snapshot_backup_max_hours"]
    tm = snaps["time_machine"]
    print(f"{len(tm)} Time Machine local snapshot(s); {len(snaps['other'])} macOS ones always kept. "
          f"Last backup: {lb['when'] or 'unknown'}" + (f" ({lb['age_h']} h ago)" if lb["age_h"] is not None else ""))
    if not delete:
        for n in tm:
            print("  ", n)
        return 0
    if not tm:
        return 0
    if lb["age_h"] is None or lb["age_h"] > mx:
        print(f"REFUSED: the last backup is {'unknown' if lb['age_h'] is None else str(lb['age_h']) + ' h old'} "
              f"(limit {mx} h). These snapshots are the only restore point since then. Run a backup first.")
        return 2
    if not confirmed:
        print("WOULD DELETE those snapshots. Re-run with --confirmed after the user's yes (and after the files).")
        return 0
    rc = 0
    for n in tm:
        m = re.match(r"com\.apple\.TimeMachine\.(.+?)\.local$", n)
        if not m:
            continue
        r, txt = run(["tmutil", "deletelocalsnapshots", m.group(1)], 120)
        print(("deleted " if r == 0 else "FAILED ") + n + ("" if r == 0 else f": {txt[:160]}"))
        rc = rc or (0 if r == 0 else 1)
    return rc


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("config")
    c.add_argument("--init", action="store_true", help="write a starter settings file (never overwrites)")
    s = sub.add_parser("state")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("scan")
    s.add_argument("--json", metavar="OUT")
    s.add_argument("--top", type=int, default=25)
    s = sub.add_parser("check-dest")
    s.add_argument("name")
    p = sub.add_parser("prove")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--sample-mb", type=int, default=0)
    m = sub.add_parser("move")
    m.add_argument("path")
    m.add_argument("--to", required=True)
    m.add_argument("--confirmed", action="store_true")
    m.add_argument("--allow-same-disk", action="store_true", help="for testing only: frees no space")
    d = sub.add_parser("delete")
    d.add_argument("paths", nargs="+")
    d.add_argument("--confirmed", action="store_true")
    n = sub.add_parser("snapshots")
    n.add_argument("--delete", action="store_true")
    n.add_argument("--confirmed", action="store_true")
    a = ap.parse_args()
    if not a.cmd:
        ap.print_help()
        return 1
    if a.cmd == "config" and a.init:
        path = config_path()
        if path.exists():
            print(f"{path} already exists; not overwritten.")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: v for k, v in DEFAULTS.items()}, indent=2) + "\n")
        print(f"wrote {path}")
        return 0
    cfg = load_config()
    if a.cmd == "config":
        show = {k: v for k, v in cfg.items() if k in DEFAULTS}
        print(f"settings from: {cfg['_source']}\nsettings file: {cfg['_path']}{'' if cfg['_exists'] else ' (not created yet)'}")
        print(json.dumps(show, indent=2))
        print("scan folders in use: " + (", ".join(map(str, cfg["scan_paths"])) or "none"))
        print("cache folders in use: " + (", ".join(map(str, cfg["cache_paths"])) or "none"))
        print("backup drives (incl. Time Machine): " + (", ".join(cfg["backup_entries"]) or "none"))
        print("cloud-synced folders, never touched: " + (", ".join(map(str, cfg["cloud_paths"])) or "none found"))
        for w in cfg["_warnings"]:
            print("warning:", w)
        return 0
    if a.cmd == "state":
        r = state(cfg)
        print(json.dumps(r, indent=1)) if a.json else print_state(r, cfg)
        return 0
    if a.cmd == "scan":
        res = scan(cfg)
        if a.json:
            Path(a.json).write_text(json.dumps(res, indent=1))
        print_scan(res, a.top)
        return 0
    if a.cmd == "check-dest":
        dd = resolve_dest(a.name, cfg)
        if not dd:
            print(f"'{a.name}' isn't an archive destination in the settings")
            return 2
        print(json.dumps(dest_status(dd, cfg), indent=1))
        return 0
    if a.cmd == "prove":
        rows = verify_tree(canon(a.src), canon(a.dst), a.sample_mb)
        print(json.dumps(rows, indent=1))
        print("ALL PROVEN" if all_proven(rows) else "NOT PROVEN: keep the original")
        return 0 if all_proven(rows) else 1
    if a.cmd == "move":
        msg, rc = do_move(a.path, a.to, cfg, a.confirmed, a.allow_same_disk)
        print(msg)
        return rc
    if a.cmd == "delete":
        return do_delete(a.paths, cfg, a.confirmed)
    if a.cmd == "snapshots":
        return do_snapshots(cfg, a.delete, a.confirmed)
    return 1


if __name__ == "__main__":
    sys.exit(main())
