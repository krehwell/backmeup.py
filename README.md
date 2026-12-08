# backmeup

Back up files and folders to your own private Telegram channel. Every file goes up as it is, so you can open and preview your photos right in Telegram.

## Install

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/krehwell/backmeup
```

## Use

```sh
backmeup login                      # once
backmeup ~/Pictures/ricoh           # back up a folder or files
backmeup list                       # what is backed up
backmeup restore ricoh ~/restored   # get it back as ~/restored/ricoh
```

- `login` asks for an api id once (create an app at [my.telegram.org/apps](https://my.telegram.org/apps)), then shows a QR. Scan it in Telegram: Settings > Devices > Link Desktop Device. It makes a private channel named "backmeup" for your backups.
- Files are sent as plain originals: not compressed, no caption.
- Each backup also gets one small `<name>.backmeup.json` file in the chat. It remembers every path and sha256, so do not delete it.
- Stopped halfway? Run the same command again. Files already there are skipped, `list` shows what is incomplete.
- Restore checks every file against its sha256 and rebuilds the folder as it was.
- Never overwrites: restore into a place where the name does not exist yet.
- Files over 1900 MiB (3900 MiB with Premium) are split into parts and joined again on restore.
- Hidden files like `.DS_Store` are left out.

## Another group

```sh
backmeup --to "Family Photos" ~/Pictures/trip   # a group or channel by name, @username or t.me link
backmeup ~/Pictures/next-trip                   # goes to "Family Photos" again, it is remembered
backmeup --to me file.zip                       # your Saved Messages
backmeup --to backmeup file.zip                 # back to the default channel
```

## Speed

It uploads over 4 connections at once. On a 64 Mbps line that is about 6.5 MB/s (81% of the line), where a plain upload gets 2.4 MB/s.

Your login lives in `~/.config/backmeup/`. Keep it private, it is full access to your Telegram.
