# make-room: free up disk space without losing anything

Disk almost full? Tell Claude Code "make room". It measures what is really using the disk, lists what can be cleared,
moved to an external drive, or deleted, with sizes and a reason for each line, and asks you one question. Nothing is
moved or deleted until you say yes.

How the "yes" works: Claude asks you in the chat, and only after your yes does it run the helper with `--confirmed`.
The helper has no prompt of its own (without `--confirmed` it only prints what it would do), so the yes is Claude
following its instructions. The hard limits below are in the code and apply either way.

- **Honest sizes:** `du` counts copy-on-write clones as full copies and promises space that never comes back. This
  sizes by allocated bytes, says "up to", and measures free space before and after.
- **Moves you can trust:** a move copies to your archive drive, reads every byte back from the drive with the cache
  off, and compares, before the original is deleted. A bad copy keeps the original. On macOS the copy is made with
  `ditto`, so Finder tags and extended attributes come along; on Linux they are copied where the system allows. The
  file contents are verified; tags and attributes are copied but not verified.
- **Hard limits in code:** never your backup drive (Time Machine's is found automatically), never system folders,
  secrets or cloud-synced folders (a Desktop or Documents folder synced to iCloud, Dropbox, OneDrive, Google
  Drive, Box, anything in `~/Library/CloudStorage`), never a git repo (bare ones too),
  never an archive copy, never a folder you marked "never touch". A folder that *contains* any of those is refused
  too, and so is a mounted drive or a folder with one inside it. Paths are compared as the same file on disk, so
  `..`, `//` or different capitals can't sneak past a rule.
- **Knows about snapshots (macOS):** deleted files stay pinned by Time Machine's local snapshots. It clears those only
  after a recent backup, and only after the files.

Built by Jason Cumbers.

## Install

Requires [Claude Code](https://claude.com/claude-code) and Python 3.8+. macOS or Linux. No other dependencies.

```bash
git clone https://github.com/jasoncumbers/claude-make-room.git
cd claude-make-room
./install.sh
```

This copies one folder: `~/.claude/skills/make-room/` (or into `$CLAUDE_CONFIG_DIR` if you set it).

## Use

In a new Claude Code session:

```
make room
my disk is full, what can go?
move old stuff from Downloads to my external drive
```

It looks in Downloads, Movies and app caches unless you say otherwise. The first time, Claude asks which folders to
look in, whether you have an archive drive, which drives are backups,
and what it must never touch, then writes your settings to `~/.config/make-room/config.json`. With no archive drive
it only reports and suggests. Folders in the settings must start with `~/` or `/`; a mistake in the file stops the
helper with a plain message rather than guessing. See [`config.example.json`](skill/make-room/config.example.json) for every setting.

You can also run the helper yourself:

```bash
python3 ~/.claude/skills/make-room/measure.py state
python3 ~/.claude/skills/make-room/measure.py scan
```

## Uninstall

```bash
./uninstall.sh
```

Your settings stay in `~/.config/make-room/`; delete that folder too if you want.

## License

MIT. See [LICENSE](LICENSE).
