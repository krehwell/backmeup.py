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
from telethon.tl.types import DocumentAttributeFilename, InputFile, InputFileBig, InputMessagesFilterDocument, PeerChannel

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

    def __init__(self, label, total, done=0, hint=" if it stops, run the same command again to resume"):
        self.label, self.total, self.base, self.hint = label, total, done, hint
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
            print(f"\r\x1b[Kheads up: about {clock(left)} to go.{self.hint}")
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


MANIFEST = ".backmeup.json"  # one small file per backup in the chat: paths, sha256 and message ids


def journal_path(ch, name):
    return os.path.join(HOME, "journal", f"{utils.get_peer_id(ch)}-{name.replace(os.sep, '_')}.jsonl")


async def index(tg, ch, cfg):
    """name -> manifest of every backup in the chat. Files carry no caption, the manifest knows them."""
    key = str(utils.get_peer_id(ch))
    known = cfg.get("manifests", {}).get(key, [])
    msgs = {m.id: m for m in (await tg.get_messages(ch, ids=known) if known else []) if m}
    # search finds manifests made on another machine; it lags a little, so fresh ones come from `known`
    async for m in tg.iter_messages(ch, search=MANIFEST, filter=InputMessagesFilterDocument):
        msgs[m.id] = m
    found = {}
    for mid in sorted(msgs):  # newest manifest of a name wins
        m = msgs[mid]
        if not (m.file and (m.file.name or "").endswith(MANIFEST)):
            continue
        try:
            b = json.loads(await tg.download_media(m, bytes))
            found[b["name"]] = {**b, "msg": m}
        except (ValueError, KeyError, TypeError):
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
    return {"sha256": h.hexdigest(), "size": total, "part_sha256": parts}


async def backup(paths, to):
    for p in paths:
        if not os.path.exists(p):
            die(f"{p} not found")
    cfg = load()
    part = PART or (3900 if cfg.get("premium") else 1900) * MIB
    async with client(cfg) as tg:
        ch = await channel(tg, cfg, to)
        have = await index(tg, ch, cfg)
        conns = await connections(tg, cfg)
        for p in paths:
            name, files = scan(os.path.abspath(p.rstrip("/")))
            if not files:
                print(f"{name}: no files in it, skipped")
                continue
            await upload(conns, ch, cfg, have.get(name), name, files, part)
        await asyncio.gather(*(c.disconnect() for c in conns[1:]))
    print("done. see it with: backmeup list")


async def upload(conns, ch, cfg, old, name, files, part):
    tg = conns[0]
    # what is already in the chat: the manifest, plus the journal of a run that was stopped before it could post one
    state = dict(old["files"]) if old else {}
    jpath = journal_path(ch, name)
    if os.path.exists(jpath):
        with open(jpath) as j:
            for line in j:
                e = json.loads(line)
                f = state.get(e["path"])
                if not f or f["sha256"] != e["sha256"]:
                    f = state[e["path"]] = {"sha256": e["sha256"], "size": e["size"], "parts": e["parts"], "msgs": {}, "part_sha256": {}}
                f["msgs"][str(e["part"])] = e["msg"]
                f["part_sha256"][str(e["part"])] = e["part_sha256"]
    # drop what was deleted from the chat since, so it gets uploaded again
    ids = [i for f in state.values() for i in f["msgs"].values()]
    alive = set()
    for k in range(0, len(ids), 100):
        alive |= {m.id for m in await tg.get_messages(ch, ids=ids[k:k + 100]) if m and m.file}
    for f in state.values():
        f["msgs"] = {p: i for p, i in f["msgs"].items() if i in alive}

    total = sum(os.path.getsize(path) for _, path in files) or 1
    bar, seen = Bar(f"checking {name}", total), 0

    def tick(n):
        nonlocal seen
        seen += n
        bar.show(seen)

    todo, skipped = [], 0
    for rel, path in files:
        f = hash_file(path, part, tick)
        o = state.get(rel)
        if not o or o["sha256"] != f["sha256"]:
            o = state[rel] = {"sha256": f["sha256"], "size": f["size"], "parts": len(f["part_sha256"]), "msgs": {}, "part_sha256": {}}
        missing = [i for i in range(o["parts"]) if str(i + 1) not in o["msgs"]]
        if missing:
            todo.append((rel, path, f, missing))
        skipped += f["size"] - sum(min(part, f["size"] - i * part) for i in missing)
    count = f"{len(files)} file{'s' * (len(files) > 1)}"
    if not todo and old and not os.path.exists(jpath):
        bar.end(f"{name}: already backed up ({count}, {size(total)}), skipped")
        return
    if skipped and todo:
        bar.end(f"{name}: resuming, {len(files) - len(todo)} of {count} already there")
    bar, sent = Bar(f"{name} [{count}]", total, done=skipped), skipped
    os.makedirs(os.path.dirname(jpath), exist_ok=True)
    try:
        with open(jpath, "a") as j:
            for rel, path, f, missing in todo:
                n = len(f["part_sha256"])
                for i in missing:
                    start, length = i * part, min(part, f["size"] - i * part)
                    fname = os.path.basename(path) if n == 1 else f"{os.path.basename(path)}.{i + 1:03d}"
                    handle = await fast_upload(conns, path, start, length, fname, lambda d, _t, base=sent: bar.show(base + d))
                    m = await tg.send_file(ch, handle, force_document=True, attributes=[DocumentAttributeFilename(fname)])
                    state[rel]["msgs"][str(i + 1)] = m.id
                    state[rel]["part_sha256"][str(i + 1)] = f["part_sha256"][i]
                    j.write(json.dumps({"path": rel, "sha256": f["sha256"], "size": f["size"], "parts": n,
                                        "part": i + 1, "msg": m.id, "part_sha256": f["part_sha256"][i]}) + "\n")
                    j.flush()
                    sent += length
    finally:
        # also runs on Ctrl-C, so the chat always knows what it holds. if this fails too, the journal still does
        missing = sum(not whole(state[rel]) for rel, _ in files)
        doc = json.dumps({"backmeup": 1, "name": name, "missing": missing, "files": state}).encode()
        m = await asyncio.shield(tg.send_file(ch, doc, force_document=True, attributes=[DocumentAttributeFilename(name + MANIFEST)]))
        if old:
            await asyncio.shield(tg.delete_messages(ch, [old["msg"].id]))
        cfg.setdefault("manifests", {})[str(utils.get_peer_id(ch))] = \
            [i for i in cfg.get("manifests", {}).get(str(utils.get_peer_id(ch)), []) if not old or i != old["msg"].id] + [m.id]
        save(cfg)
        os.remove(jpath)
    bar.end(f"{name}: backed up, {count}, {size(total)}")


async def list_(to):
    cfg = load()
    async with client(cfg) as tg:
        found = await index(tg, await channel(tg, cfg, to), cfg)
    if not found:
        print("nothing backed up yet. try: backmeup ~/Pictures/some-folder")
        return
    for b in sorted(found.values(), key=lambda b: b["msg"].date):
        files = [f for f in b["files"].values() if whole(f)]
        state = f"  INCOMPLETE, {b['missing']} files to go, run the backup again to finish" if b["missing"] else ""
        print(f"{b['msg'].date.astimezone():%Y-%m-%d %H:%M}  {size(sum(f['size'] for f in files)):>9}  "
              f"{len(files):>5} file{'s' * (len(files) > 1):1}  {b['name']}{state}")


async def restore(name, out, to):
    cfg = load()
    async with client(cfg) as tg:
        ch = await channel(tg, cfg, to)
        found = await index(tg, ch, cfg)
        match = [n for n in found if n == name] or [n for n in found if n.startswith(name)]
        if not match:
            die(f"no backup named {name}. see what is there: backmeup list")
        if len(match) > 1:
            die(f"{name} matches {', '.join(sorted(match))}. use the full name")
        b = found[match[0]]
        files = {rel: f for rel, f in b["files"].items() if whole(f)}
        target = os.path.join(out, b["name"])
        if os.path.exists(target):
            die(f"{target} already exists, restore into another dir: backmeup restore {name} <dir>")
        if b["missing"]:
            print(f"warning: this backup was stopped early, {b['missing']} files never got uploaded")
        ids, msgs = [i for f in files.values() for i in f["msgs"].values()], {}
        for k in range(0, len(ids), 100):
            msgs.update({m.id: m for m in await tg.get_messages(ch, ids=ids[k:k + 100]) if m and m.file})
        gone = [rel or b["name"] for rel, f in files.items() if any(i not in msgs for i in f["msgs"].values())]
        if gone:
            die(f"{len(gone)} file(s) were deleted from the chat ({', '.join(gone[:3])}{'...' * (len(gone) > 3)}). back the folder up again to refill them")
        total = sum(f["size"] for f in files.values()) or 1
        count = f"{len(files)} file{'s' * (len(files) > 1)}"
        bar, got = Bar(f"{b['name']} [{count}]", total, hint=""), 0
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
                        ph = hashlib.sha256()
                        async for chunk in conns[k % len(conns)].iter_download(msgs[f["msgs"][str(i)]].media, request_size=MIB):
                            w.write(chunk)
                            h.update(chunk)
                            ph.update(chunk)
                            got += len(chunk)
                            bar.show(got)
                        if ph.hexdigest() != f["part_sha256"][str(i)]:
                            die(f"\n{rel or b['name']} came back damaged (sha256 differs), kept as {dst}.part. run restore again")
            if h.hexdigest() != f["sha256"]:
                die(f"\n{rel or b['name']} sha256 differs from the original, kept as {dst}.part")
            os.rename(dst + ".part", dst)

        await asyncio.gather(*(fetch(k, rel, f) for k, (rel, f) in enumerate(sorted(files.items()))))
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
