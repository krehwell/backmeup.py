"""backmeup: back up files and folders to your own private Telegram channel.

  backmeup login                   scan a QR with Telegram, once
  backmeup <file or folder>...     back up, every file as it is so you can open it in Telegram
  backmeup list                    what is backed up
  backmeup restore <name> [dir]    download into dir/<name>, every file checked by sha256

  stopped halfway? run the same command again, files already there are skipped

  --to <group>   use another group or channel (name, @username or t.me link), "me" for Saved Messages.
                 remembered: later runs keep using it until the next --to. default: your "backmeup" channel
"""
import asyncio
import getpass
import hashlib
import json
import os
import random
import sys
import time

import qrcode
from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import DocumentAttributeFilename, InputFile, InputFileBig, PeerChannel

HOME = os.path.expanduser("~/.config/backmeup")
CONFIG = os.path.join(HOME, "config.json")
SESSION = os.path.join(HOME, "backmeup")  # telethon adds .session; full account access, kept 600
CHANNEL = "backmeup"
MIB = 1024 * 1024
# Telegram caps a file at 2000 MiB (4000 MiB with Premium); stay a bit under.
PART = int(os.environ.get("BACKMEUP_PART_MB", 0)) * MIB or None


def die(msg):
    sys.exit(f"error: {msg}")


def size(n):
    for unit, d in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= d:
            return f"{n / d:.2f} {unit}" if unit == "GB" else f"{n / d:.1f} {unit}"
    return f"{n} B"


def clock(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


class Bar:
    """One progress line for a whole job: 42.0%  4.20 GB/10.00 GB  6.1 MB/s  ~15m50s left"""

    def __init__(self, label, total, done=0):
        self.label, self.total, self.base = label, total, done
        self.start = self.last = time.time()
        self.warned = False

    def part(self, offset):
        return lambda done, _total: self.show(offset + done)

    def show(self, done):
        now = time.time()
        if now - self.last < 1 and done < self.total:
            return
        self.last = now
        speed = (done - self.base) / max(now - self.start, 1e-6)
        left = (self.total - done) / speed if speed > 0 else 0
        if not self.warned and now - self.start > 10 and left > 300:
            self.warned = True
            print(f"\r\x1b[Kheads up: about {clock(left)} to go. if it stops, run the same command again to resume")
        print(f"\r\x1b[K{self.label}  {done * 100 / self.total:.1f}%  {size(done)}/{size(self.total)}  "
              f"{speed / 1e6:.1f} MB/s  ~{clock(left)} left", end="", flush=True)

    def end(self, msg):
        print(f"\r\x1b[K{msg}")


CHUNK = 512 * 1024  # Telegram's max piece size
# Measured on a 64 Mbps line: old one-piece-at-a-time 2.4 MB/s, 1 connection x 8 pieces 4.8 MB/s,
# 4 connections x 4 pieces 6.5 MB/s (81% of the line). More than that got slower.
CONNS = int(os.environ.get("BACKMEUP_CONNS", 4))
PER_CONN = int(os.environ.get("BACKMEUP_PER_CONN", 4))


async def connections(tg, cfg):
    """Extra connections on the same login, for uploading pieces side by side."""
    s = StringSession.save(tg.session)
    extra = [TelegramClient(StringSession(s), cfg["api_id"], cfg["api_hash"]) for _ in range(CONNS - 1)]
    await asyncio.gather(*(c.connect() for c in extra))
    return [tg] + extra


async def fast_upload(conns, path, start, length, name, progress):
    """Upload bytes [start, start+length) of path as one Telegram file, pieces spread over all connections."""
    big = length > 10 * MIB
    n = max(1, -(-length // CHUNK))
    fid = random.getrandbits(63)
    sems = [asyncio.Semaphore(PER_CONN) for _ in conns]
    done = 0
    fd = os.open(path, os.O_RDONLY)

    async def put(i):
        nonlocal done
        k = i % len(conns)
        async with sems[k]:
            data = os.pread(fd, min(CHUNK, length - i * CHUNK), start + i * CHUNK)
            req = SaveBigFilePartRequest(fid, i, n, data) if big else SaveFilePartRequest(fid, i, data)
            for attempt in range(5):
                try:
                    if not await conns[k](req):
                        raise ConnectionError("Telegram refused a piece")
                    break
                except (ConnectionError, errors.RPCError) as e:
                    if attempt == 4 or isinstance(e, errors.FloodWaitError):
                        raise
                    await asyncio.sleep(2 ** attempt)
            done += len(data)
            progress(done, length)

    try:
        await asyncio.gather(*(put(i) for i in range(n)))
    finally:
        os.close(fd)
    return InputFileBig(fid, n, name) if big else InputFile(fid, n, name, "")


def load():
    if not os.path.exists(CONFIG):
        die("not logged in, run: backmeup login")
    with open(CONFIG) as f:
        return json.load(f)


def save(cfg):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    with open(os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(cfg, f)


def client(cfg):
    return TelegramClient(SESSION, cfg["api_id"], cfg["api_hash"], flood_sleep_threshold=3600)  # wait out rate limits


async def channel(tg, cfg, to=None):
    """Where backups go: --to if given (and remembered), else the last --to, else the backmeup channel."""
    if to:
        if to.lower() in ("me", "saved"):
            ent = await tg.get_me()
        elif to.lower() == CHANNEL:
            ent = await tg.get_entity(PeerChannel(cfg["channel"]))
        else:
            ent = None
            if to.startswith(("@", "http", "t.me")):
                try:
                    ent = await tg.get_entity(to)
                except ValueError:
                    die(f"can't open {to}. check the name or link")
            else:
                chats = [d async for d in tg.iter_dialogs() if d.is_group or d.is_channel]
                hits = [d for d in chats if d.title.lower() == to.lower()] or \
                       [d for d in chats if d.title.lower().startswith(to.lower())]
                if not hits:
                    die(f"no group or channel named {to} in your chats")
                if len(hits) > 1:
                    die(f"{to} matches {', '.join(d.title for d in hits[:5])}. use the full name or @username")
                ent = hits[0].entity
        cfg["to"] = utils.get_peer_id(ent)
        save(cfg)
    try:
        ent = await tg.get_entity(cfg.get("to") or PeerChannel(cfg["channel"]))
    except (ValueError, KeyError):
        die("can't find where backups go. run: backmeup login, or pick one with --to <group>")
    me = await tg.get_me()
    title = "Saved Messages" if ent.id == me.id else ent.title
    print(f"to: {title}{' (remembered, change with --to)' if not to and cfg.get('to') else ''}")
    return ent


async def login():
    cfg = json.load(open(CONFIG)) if os.path.exists(CONFIG) else {}
    if "api_id" not in cfg:
        print("1. open https://my.telegram.org/apps, log in, create an app (any name)")
        print("2. paste its two values here\n")
        try:
            cfg["api_id"] = int(input("api_id: ").strip())
        except ValueError:
            die("api_id is a number, copy it from my.telegram.org/apps")
        cfg["api_hash"] = input("api_hash: ").strip()
        save(cfg)
    tg = client(cfg)
    await tg.connect()  # not "async with": that asks for a phone number before the QR
    try:
        if not await tg.is_user_authorized():
            print("\nscan this in Telegram on your phone: Settings > Devices > Link Desktop Device\n")
            qr = await tg.qr_login()
            while True:
                q = qrcode.QRCode(border=1)
                q.add_data(qr.url)
                q.print_ascii(invert=True)
                try:
                    await qr.wait(timeout=max(5, (qr.expires.timestamp() - time.time())))
                    break
                except asyncio.TimeoutError:
                    print("QR expired, here is a new one\n")
                    await qr.recreate()
                except errors.SessionPasswordNeededError:
                    await tg.sign_in(password=getpass.getpass("2FA password: "))
                    break
        os.chmod(SESSION + ".session", 0o600)
        me = await tg.get_me()
        if "channel" not in cfg:
            async for d in tg.iter_dialogs():
                if d.is_channel and d.title == CHANNEL and d.entity.creator:
                    cfg["channel"] = d.entity.id
                    break
            else:
                r = await tg(CreateChannelRequest(title=CHANNEL, about="backups by backmeup", broadcast=True))
                cfg["channel"] = r.chats[0].id
            save(cfg)
        cfg["premium"] = bool(me.premium)
        save(cfg)
    finally:
        await tg.disconnect()
    print(f"ok: logged in as {me.first_name}, backups go to your private \"{CHANNEL}\" channel")


TAG = "#backmeup "


def caption(name, rel, f, of, part=None):
    """Readable in the chat, and all restore needs:
    #backmeup ricoh/sub/R0001.JPG
    sha256:<hex> size:<bytes> of:<files in this backup> [part:1/3 part_sha256:<hex>]"""
    line = f"sha256:{f['sha256']} size:{f['size']} of:{of}"
    if part:
        line += f" part:{part[0]}/{part[1]} part_sha256:{part[2]}"
    return f"{TAG}{name}/{rel}\n{line}" if rel else f"{TAG}{name}\n{line}"


async def index(tg, ch):
    """name -> {"files": {rel: file}, "date", "of"} from the captions in the chat. Newest copy of a file wins."""
    found = {}
    async for m in tg.iter_messages(ch):  # no search=: Telegram search lags behind fresh uploads
        try:
            head, line = (m.message or "").split("\n")[:2]
            if not head.startswith(TAG) or not m.file:
                continue
            name, _, rel = head[len(TAG):].partition("/")
            kv = dict(x.split(":", 1) for x in line.split())
            part, parts = (int(x) for x in kv.get("part", "1/1").split("/"))
            b = found.setdefault(name, {"name": name, "files": {}, "date": m.date, "of": int(kv["of"])})
            f = b["files"].setdefault(rel, {"sha256": kv["sha256"], "size": int(kv["size"]), "parts": parts, "msgs": {}})
            if f["sha256"] == kv["sha256"]:
                f["msgs"].setdefault(part, (m, kv.get("part_sha256", kv["sha256"])))
        except (ValueError, KeyError):
            continue
    return found


def whole(f):
    return len(f["msgs"]) == f["parts"]


def scan(p):
    """(name, [(rel, path)]) for a file or a folder. Hidden files like .DS_Store are left out."""
    name = os.path.basename(p)
    if os.path.isfile(p):
        return name, [("", p)]
    files = []
    for root, dirs, names in os.walk(p):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        files += [(os.path.relpath(os.path.join(root, n), p), os.path.join(root, n))
                  for n in sorted(names) if not n.startswith(".")]
    return name, files


def hash_file(path, part, tick):
    """sha256 of the file and of each part, in one read."""
    total = os.path.getsize(path)
    h, parts = hashlib.sha256(), []
    with open(path, "rb") as f:
        for start in range(0, max(total, 1), part):
            ph, left = hashlib.sha256(), min(part, total - start)
            while left > 0:
                chunk = f.read(min(8 * MIB, left))
                h.update(chunk)
                ph.update(chunk)
                left -= len(chunk)
                tick(len(chunk))
            parts.append(ph.hexdigest())
    return {"sha256": h.hexdigest(), "size": total, "part_shas": parts}


async def backup(paths, to):
    for p in paths:
        if not os.path.exists(p):
            die(f"{p} not found")
    cfg = load()
    part = PART or (3900 if cfg.get("premium") else 1900) * MIB
    async with client(cfg) as tg:
        ch = await channel(tg, cfg, to)
        have = await index(tg, ch)
        conns = await connections(tg, cfg)
        for p in paths:
            name, files = scan(os.path.abspath(p.rstrip("/")))
            if not files:
                print(f"{name}: no files in it, skipped")
                continue
            await upload(conns, ch, have.get(name, {"files": {}})["files"], name, files, part)
        await asyncio.gather(*(c.disconnect() for c in conns[1:]))
    print("done. see it with: backmeup list")


async def upload(conns, ch, old, name, files, part):
    tg = conns[0]
    total = sum(os.path.getsize(path) for _, path in files) or 1
    bar, seen = Bar(f"checking {name}", total), 0

    def tick(n):
        nonlocal seen
        seen += n
        bar.show(seen)

    todo, skipped = [], 0
    for rel, path in files:
        f = hash_file(path, part, tick)
        o = old.get(rel)
        missing = [i for i in range(len(f["part_shas"]))
                   if not (o and o["sha256"] == f["sha256"] and i + 1 in o["msgs"])]
        if missing:
            todo.append((rel, path, f, missing))
        skipped += f["size"] - sum(min(part, f["size"] - i * part) for i in missing)
    count = f"{len(files)} file{'s' * (len(files) > 1)}"
    if not todo:
        bar.end(f"{name}: already backed up ({count}, {size(total)}), skipped")
        return
    if skipped:
        bar.end(f"{name}: resuming, {len(files) - len(todo)} of {count} already there")
    bar, sent = Bar(f"{name} [{count}]", total, done=skipped), skipped
    for rel, path, f, missing in todo:
        n = len(f["part_shas"])
        for i in missing:
            start, length = i * part, min(part, f["size"] - i * part)
            fname = os.path.basename(path) if n == 1 else f"{os.path.basename(path)}.{i + 1:03d}"
            handle = await fast_upload(conns, path, start, length, fname, lambda d, _t, base=sent: bar.show(base + d))
            await tg.send_file(ch, handle, force_document=True, attributes=[DocumentAttributeFilename(fname)],
                               caption=caption(name, rel, f, len(files), (i + 1, n, f["part_shas"][i]) if n > 1 else None))
            sent += length
    bar.end(f"{name}: backed up, {count}, {size(total)}")


async def list_(to):
    cfg = load()
    async with client(cfg) as tg:
        found = await index(tg, await channel(tg, cfg, to))
    if not found:
        print("nothing backed up yet. try: backmeup ~/Pictures/some-folder")
        return
    for b in sorted(found.values(), key=lambda b: b["date"]):
        files = b["files"].values()
        got = sum(whole(f) for f in files)
        state = "" if got >= b["of"] else f"  INCOMPLETE {got}/{b['of']} files, run the backup again to finish"
        print(f"{b['date'].astimezone():%Y-%m-%d %H:%M}  {size(sum(f['size'] for f in files)):>9}  "
              f"{len(files):>5} file{'s' * (len(files) > 1):1}  {b['name']}{state}")


async def restore(name, out, to):
    cfg = load()
    async with client(cfg) as tg:
        found = await index(tg, await channel(tg, cfg, to))
        match = [n for n in found if n == name] or [n for n in found if n.startswith(name)]
        if not match:
            die(f"no backup named {name}. see what is there: backmeup list")
        if len(match) > 1:
            die(f"{name} matches {', '.join(sorted(match))}. use the full name")
        b = found[match[0]]
        broken = [rel or b["name"] for rel, f in b["files"].items() if not whole(f)]
        if broken:
            die(f"{len(broken)} file(s) not fully uploaded ({', '.join(broken[:3])}...), run the backup again first")
        target = os.path.join(out, b["name"])
        if os.path.exists(target):
            die(f"{target} already exists, restore into another dir: backmeup restore {name} <dir>")
        if len(b["files"]) < b["of"]:
            print(f"warning: this backup was stopped early, it has {len(b['files'])} of {b['of']} files")
        total = sum(f["size"] for f in b["files"].values()) or 1
        count = f"{len(b['files'])} file{'s' * (len(b['files']) > 1)}"
        bar, got = Bar(f"{b['name']} [{count}]", total), 0
        root = os.path.realpath(target)
        conns = await connections(tg, cfg)
        slots = asyncio.Semaphore(len(conns))  # one file per connection at a time

        async def fetch(k, rel, f):
            nonlocal got
            dst = os.path.realpath(os.path.join(target, rel)) if rel else root
            if dst != root and not dst.startswith(root + os.sep):
                die(f"\nrefusing {rel}: it points outside {target}")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            h = hashlib.sha256()
            async with slots:
                with open(dst + ".part", "wb") as w:
                    for i in range(1, f["parts"] + 1):
                        msg, want = f["msgs"][i]
                        ph = hashlib.sha256()
                        async for chunk in conns[k % len(conns)].iter_download(msg.media, request_size=MIB):
                            w.write(chunk)
                            h.update(chunk)
                            ph.update(chunk)
                            got += len(chunk)
                            bar.show(got)
                        if ph.hexdigest() != want:
                            die(f"\n{rel or b['name']} came back damaged (sha256 differs), kept as {dst}.part. run restore again")
            if h.hexdigest() != f["sha256"]:
                die(f"\n{rel or b['name']} sha256 differs from the original, kept as {dst}.part")
            os.rename(dst + ".part", dst)

        await asyncio.gather(*(fetch(k, rel, f) for k, (rel, f) in enumerate(sorted(b["files"].items()))))
        await asyncio.gather(*(c.disconnect() for c in conns[1:]))
        bar.end(f"{b['name']}: restored {count}, {size(total)}, every sha256 matches the original")
    print(f"done: {target}")


def main():
    a, to = sys.argv[1:], None
    if "--to" in a:
        i = a.index("--to")
        if i + 1 >= len(a):
            sys.exit("error: --to needs a group name, @username, t.me link or \"me\"")
        to = a[i + 1]
        del a[i:i + 2]
    try:
        if a == ["login"]:
            asyncio.run(login())
        elif a == ["list"]:
            asyncio.run(list_(to))
        elif a[:1] == ["restore"] and len(a) in (2, 3):
            asyncio.run(restore(a[1], a[2] if len(a) == 3 else ".", to))
        elif a and a[0] not in ("-h", "--help", "help", "restore", "list", "login"):
            asyncio.run(backup(a, to))
        else:
            sys.exit(__doc__)
    except KeyboardInterrupt:
        sys.exit("\nstopped. run the same command again, finished parts are kept")
    except errors.FloodWaitError as e:
        sys.exit(f"\nTelegram asks to wait {clock(e.seconds)} before more requests, then run the same command again")
    except ConnectionError as e:
        sys.exit(f"\nno connection to Telegram ({e}). check the internet and run the same command again")


if __name__ == "__main__":
    main()
