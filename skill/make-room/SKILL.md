---
name: make-room
description: Free up disk space without losing anything. Measures what is using the disk, lists what could safely be cleared, moved to an archive drive, or deleted, with real sizes and the reason for each, then asks the user ONE question. Nothing is moved or deleted before their yes; every move is copied, read back from the drive and compared byte for byte before the original goes; backup drives are never used as storage. Use when the user says "make room", "disk is full", "free up space", "clear the disk", "low disk", "out of storage", "what's using my disk", or "move old files to my external drive". NOT for deleting archive or backup copies (only the user does that, by hand), for system folders, or for other machines' disks.
---

# make-room

One job: get free space back, show the user exactly what would go and why it's safe, take one yes, act on exactly
that list, and prove the space came back.

The helper does the measuring and enforces the safety rules in code:

```bash
python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/make-room/measure.py" <command>
```

Commands: `config`, `state`, `scan`, `check-dest`, `prove`, `move`, `delete`, `snapshots` (`--help` for flags).
`move`, `delete` and `snapshots --delete` only print what they would do until given `--confirmed`. Use the helper
rather than hand-rolled `du`, `rm` or `cp`: the checks live there.

## Never

- **Never move or delete anything before the user's explicit yes to that exact list.** No globs, no "and similar".
  The helper has no prompt of its own: `--confirmed` is you passing on their yes, so never pass it without one.
- **A folder that contains a protected place is protected too.** Deleting a folder deletes everything inside it, so
  the helper refuses any path that is inside, or holds, a never-touch folder, an archive destination, a backup drive,
  home, a secret or synced folder, a system folder, or a git repo, and any folder that is, or holds, a mounted
  drive. It checks symlinks by where they point, too. Paths are compared as the same file on disk, never as typed:
  `foo/..`, `./`, `//` and a different letter case can't slip past a rule. `scan` lists such folders as KEEP with the reason, never as an
  offer; name the items inside them instead.
- **Never write to a backup drive or use one as storage.** Backup drives (listed in the settings, plus the Time
  Machine destination, found automatically) are refused by the helper. A backup drive that also holds archive copies
  stops being a clean backup, and its free space belongs to the backup.
- **Never delete an archive copy.** The archive is the only copy once a move is done; the user deletes there by hand.
- **Never touch system folders, the home folder itself, secrets (`.ssh`, keychains), or cloud-synced folders**
  (iCloud Drive, a Desktop or Documents folder synced to iCloud, anything under `~/Library/CloudStorage`, and
  folders named like Dropbox, "Dropbox (Personal)", "OneDrive - Company", Google Drive or Box, or marked by a sync
  app). The helper checks the item, every folder above it and everything inside it; `config` and `state` list the
  synced folders it found. Deleting in a synced folder deletes the cloud copy too, and a file
  there may be only a placeholder. The helper refuses all of these whatever the settings say.
- **Never `rm` a git repo or worktree** (including a bare repo: a folder with `HEAD`, `objects/` and `refs/`). Git
  keeps a record of worktrees; remove one with `git worktree remove`, and leave repos to the user.
- **Never trust `du` totals.** It counts every copy-on-write clone (APFS, btrfs) as a full copy, so it can promise
  space that deleting never frees. The helper sizes by allocated bytes, hard links once, and every size is an
  **upper bound** ("up to X GB"). The only true number is free space measured before and after.
- **Never list drives with `mount`, `diskutil list` or `lsof`.** One unplugged or hung external drive can freeze them
  all. The helper reads free space directly and gives every outside command a timeout.
- **Moving to the Trash frees nothing** until the Trash is emptied. Emptying it is the user's call.
- **Never clear while a "busy" app runs** (settings: `hold_if_running`, e.g. a recording or render app). Deleting
  and copying compete for the disk and can make it drop work. `state` says HOLD; stop there.

## Step 0: first run, settings

Run `measure.py config`. If it says the settings file is "not created yet", set it up with the user before anything
else. Ask, in one short message:

1. **Which folders should I look in?** Default: Downloads and Movies, plus app caches. Desktop and Documents are
   left out on purpose: macOS often syncs them to iCloud, and the helper refuses any folder it finds cloud-synced.
2. **Do you have an external or archive drive for old files?** Its name and the folder on it to use (e.g.
   `/Volumes/Archive/make-room`). None is fine: then make-room only reports and suggests.
3. **Any backup drives** (Time Machine or other) that must never be used as storage? Time Machine's is found
   automatically.
4. **Any folders I must never touch?** (a current project, a client folder, a photo library)
5. Optional: apps that mean "busy, don't clear now", and a free-space target in GB.

Then run `measure.py config --init` (writes the defaults to `~/.config/make-room/config.json`; `MAKE_ROOM_CONFIG`
overrides the path), edit that file with their answers (`config.example.json` beside this file shows every key), and
run `measure.py config` again to show them what's in force, including any warnings (a folder too broad or protected
is skipped, and the warning says so).

Every folder in the settings starts with `~/` or `/`. A relative entry would mean a different folder depending on
where the helper runs, so the helper refuses the whole file with a plain error, as it does for a wrong type (text
where a list belongs, a word where a number belongs). `$NAMES` are never expanded, in the settings or in typed
paths: a `$` can be part of a real file name.

Settings: `scan`, `caches`, `archive_destinations` (`name` + `path`), `never_touch`, `backup_drives` (a drive name or
a path), `hold_if_running`, `recent_days` (newer is always kept, default 7), `old_after_days` (older is an archive
candidate, default 30), `large_file_mb` (the big-files list, default 500), `target_free_gb`,
`snapshot_backup_max_hours` (default 24), `leave_note` (a small `<name>.moved.txt` where a moved item was).

## Step 1: measure

```bash
python3 .../measure.py state
```

Report as measured facts: free space now (and the target, if set), the Trash's size, archive drives (connected?
free space? same disk?), backup drives, and on macOS the local Time Machine snapshots and the last backup time. Never
copy a free-space number from an earlier note; measure it. A `HOLD` verdict stops here: say what's running.

## Step 2: candidates

```bash
python3 .../measure.py scan --json <scratch>/scan.json
```

Only the configured scan and cache folders are searched, never the whole home folder (slow, and full of things that
aren't yours to judge). Each top-level item gets a verdict:

| Verdict | Means | Goes on the list as |
|---|---|---|
| `CLEAR?` | a cache: it refills itself | "clear" (with its app closed) |
| `DELETE?` | an installer or download archive, past `recent_days` | "delete": check it isn't the only copy |
| `MOVE?` | untouched `old_after_days`+, an archive drive is connected | "move to <archive>" |
| `OLD` | untouched `old_after_days`+, no archive drive | **the user's call by name**, never in the default list |
| `KEEP` | recent, in use, or a git repo | "not touched", with the reason |

The big-files list shows single large files and flags any with the same name and size elsewhere: a likely duplicate
or clone. Say "up to X GB, probably less" for those (deleting one of two clones frees only what differs).

Read the list with judgment before showing it: a name that looks like someone's only copy of something (a project
export, a recording, a scan) goes to "needs your word by name", not the default list.

## Step 3: snapshots (macOS)

Time Machine keeps hourly local snapshots, and **deleting files frees nothing while a snapshot still holds them**
(free space can lag by a day). Deleting the snapshots is often the biggest win, but a local snapshot is the only
restore point for anything changed since the last backup. So:

- Offer it only when `state` says `snapshots may be offered: True` (last backup within
  `snapshot_backup_max_hours`). Otherwise say in one line: "your last backup was <time>; run one backup, then I can
  clear the snapshots."
- Apple gives no per-snapshot size, so its gain can't be measured beforehand. Say so; don't guess a number.
- Order: **files first, then snapshots.** Time Machine takes a new snapshot within minutes, and it pins whatever
  exists then.
- macOS's own `com.apple.os.update-*` snapshots always stay. The helper only touches Time Machine's.

## Step 4: one page, one yes

Show the user (a short table in chat, or an HTML page if they prefer):

1. **Where the disk stands:** free now (vs the target), what's running, backup state.
2. **The list, in groups, each with a subtotal "up to X GB":** caches to clear; installers to delete; files to move
   to <archive> (each with its size and age); snapshots (only if allowed).
3. **Not touched, and why** (short).
4. **Needs your word by name** (never in the yes): `OLD` items with no archive drive, possible only copies.
5. **The total** "up to X GB; free would go from A to about B (clones and snapshots can make it less)", and **one
   question**: "Do exactly this list? Say yes, or tell me what to take off."

## Step 5: after the yes

1. **Re-check:** run `state` again. If it now says HOLD, stop and say so.
2. **Act on exactly the list, one path per command:**
   - moves: `measure.py move "<path>" --to <archive name> --confirmed`. It copies into a hidden partial folder
     (on macOS with `ditto`, which keeps Finder tags and extended attributes), flushes it to the drive, reads every
     byte back with the cache off and compares, and only then renames the copy into place and deletes the original.
     The contents are verified; tags and attributes are copied, not verified. If the original changed while it was
     being copied (a file added, removed or edited), nothing is deleted: both copies stay, and you tell the user. Any mismatch keeps the original and removes the bad copy: tell the user
     the drive may be corrupting writes, and don't retry blindly.
   - deletes: `measure.py delete "<path>" --confirmed`. A locked or in-use file doesn't stop the run: that item is
     reported as FAILED (a folder may be partly gone), the rest go ahead, and the last line gives the counts.
   - snapshots last: `measure.py snapshots --delete --confirmed`.
   - A refusal from the helper is final for that item: report it, don't work around it.
3. **Re-measure:** `state` right away and again after a few minutes (APFS frees space in the background). Say the
   truth: "free went from A to B; I estimated up to X." If the gain is far under the estimate, name the likely
   reason (clones, a snapshot still holding the blocks).

## Checking a copy without moving

`measure.py prove <original> <copy>` compares a file or folder byte for byte, cache off. `--sample-mb N` compares
only the first and last N MB: a quick look, never proof, and a sample never puts anything on the delete list.

## Platforms

macOS is the main target. On Linux everything works except snapshots (skipped) and Time Machine detection; list
backup drives by path or by their mount folder's name. Cache dropping for read-back is advisory on Linux.
