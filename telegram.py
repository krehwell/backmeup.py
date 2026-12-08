# /// script
# requires-python = ">=3.10"
# dependencies = ["telethon"]
# ///
"""Back up files to your own Telegram Saved Messages, and get them back.

uv run telegram.py login                 log in once (api id from my.telegram.org/apps)
uv run telegram.py send <file>...        upload, skips files already there
uv run telegram.py get <name> [dir]      download every file whose name starts with <name>, check sha256

Files go up as they are (no video needed), up to 2 GB each (4 GB with Premium).
Split bigger ones first: split -b 1900m big.zip big.zip.part-
"""
import asyncio
import hashlib
import json
import os
import sys
import time

from telethon import TelegramClient

HOME = os.path.expanduser("~/.config/backmeupbyvid")
CONFIG = os.path.join(HOME, "telegram.json")
SESSION = os.path.join(HOME, "telegram")  # telethon adds .session; this file is full account access
TAG = "backmeupbyvid sha256:"


def die(msg):
    sys.exit(f"error: {msg}")


def size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def bar(label):
    start = time.time()
    last = [0.0]

    def tick(done, total):
        now = time.time()
        if now - last[0] < 1 and done < total:
            return
        last[0] = now
        speed = done / max(now - start, 1e-6)
        left = (total - done) / speed if speed else 0
        print(f"\r\x1b[K{label}  {done * 100 / total:.1f}%  {size(done)}/{size(total)}  "
              f"{speed / 1e6:.1f} MB/s  ~{int(left // 60)}m{int(left % 60):02d}s left", end="", flush=True)

    return tick


def client():
    if not os.path.exists(CONFIG):
        die("not logged in, run: uv run telegram.py login")
    with open(CONFIG) as f:
        c = json.load(f)
    return TelegramClient(SESSION, c["api_id"], c["api_hash"])


async def backups(tg):
    """name -> (message, sha256) for every backup in Saved Messages."""
    found = {}
    async for m in tg.iter_messages("me", search=TAG):
        if m.file and m.message and m.message.startswith(TAG):
            found.setdefault(m.file.name, (m, m.message[len(TAG):].strip()))
    return found


async def login():
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    if not os.path.exists(CONFIG):
        print("create an app at https://my.telegram.org/apps (any name), then paste its values")
        api_id = int(input("api_id: ").strip())
        api_hash = input("api_hash: ").strip()
        with open(os.open(CONFIG, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            json.dump({"api_id": api_id, "api_hash": api_hash}, f)
    async with client() as tg:
        await tg.start()  # asks phone, login code and 2FA password if set
        me = await tg.get_me()
    os.chmod(SESSION + ".session", 0o600)
    print(f"ok: logged in as {me.first_name} (@{me.username}), files go to Saved Messages")


async def send(paths):
    for p in paths:
        if not os.path.isfile(p):
            die(f"{p} is not a file (zip a folder first)")
        if os.path.getsize(p) > 2_000 * 1024 * 1024:
            die(f"{p} is {size(os.path.getsize(p))}, over Telegram's 2 GB. split it: split -b 1900m {p} {p}.part-")
    async with client() as tg:
        have = await backups(tg)
        for i, p in enumerate(paths, 1):
            name = os.path.basename(p)
            label = f"[{i}/{len(paths)}] {name}"
            print(f"{label}: hashing...", end="", flush=True)
            digest = sha256(p)
            if name in have and have[name][1] == digest:
                print(f"\r\x1b[K{label}: already uploaded, skipped")
                continue
            if name in have:
                print(f"\r\x1b[Kwarning: {name} is already there with different content, uploading the new one too")
            await tg.send_file("me", p, caption=TAG + digest, force_document=True, progress_callback=bar(label))
            print(f"\r\x1b[K{label}: uploaded {size(os.path.getsize(p))}")
    print("done. get them back with: uv run telegram.py get <name>")


async def get(prefix, out):
    os.makedirs(out, exist_ok=True)
    async with client() as tg:
        found = sorted((n, v) for n, v in (await backups(tg)).items() if n.startswith(prefix))
        if not found:
            die(f"no backup named {prefix}* in Saved Messages")
        print(f"{len(found)} file(s): {', '.join(n for n, _ in found)}")
        bad = []
        for i, (name, (msg, digest)) in enumerate(found, 1):
            dst = os.path.join(out, name)
            if os.path.exists(dst):
                die(f"{dst} already exists, pick another dir or delete it first")
            label = f"[{i}/{len(found)}] {name}"
            await tg.download_media(msg, dst + ".part", progress_callback=bar(label))
            if sha256(dst + ".part") == digest:
                os.rename(dst + ".part", dst)
                print(f"\r\x1b[K{label}: ok, sha256 matches")
            else:
                bad.append(name)
                print(f"\r\x1b[Kerror: {name} sha256 does not match, damaged copy kept in {dst}.part")
    if bad:
        die(f"{len(bad)} file(s) damaged: {', '.join(bad)}. run get again for them")
    print(f"done: {out}. split parts? join them: cat {prefix}* > <name>")


if __name__ == "__main__":
    a = sys.argv[1:]
    try:
        if a == ["login"]:
            asyncio.run(login())
        elif a[:1] == ["send"] and len(a) > 1:
            asyncio.run(send(a[1:]))
        elif a[:1] == ["get"] and len(a) in (2, 3):
            asyncio.run(get(a[1], a[2] if len(a) == 3 else "."))
        else:
            sys.exit(__doc__)
    except KeyboardInterrupt:
        sys.exit("\nstopped. run the same command again, finished files are skipped")
