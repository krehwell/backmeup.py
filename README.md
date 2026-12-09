# backmeup

Back up files and folders to your own private Telegram channel. Every file goes up as it is, so you can open and preview your photos right in Telegram.

## Install

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/krehwell/backmeup.py
```

## First time

Telegram wants every user to have their own api id. It is free and you do it once, about 2 minutes:

1. Open [my.telegram.org/apps](https://my.telegram.org/apps) and log in with your phone number.
2. Fill in "App title" and "Short name" with anything, then press "Create application".
3. Run `backmeup login` and paste the `api_id` and `api_hash` from that page.
4. Scan the QR it shows: Telegram on your phone > Settings > Devices > Link Desktop Device.

Login makes a private channel named "backmeup" for your backups. On a new machine, do steps 3 and 4 again with the same api id. Your old backups show up in `backmeup list`.

## Use

```sh
backmeup ~/Pictures/ricoh           # back up a folder or files
backmeup list                       # what is backed up
backmeup restore ricoh ~/restored   # get it back as ~/restored/ricoh
```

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
