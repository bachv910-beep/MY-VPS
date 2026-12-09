#!/usr/bin/env python3
"""Cloud Termux - single file, Python standard library only.
Run:  python cloud_termux.py   then open http://localhost:8080
Env:  PORT (8080), HOST (127.0.0.1), WORKDIR (./workspace), APP_PASSWORD (optional)"""
import asyncio, os, json, hmac, hashlib, base64, struct, fcntl, termios, pty, signal, shutil
import mimetypes, urllib.parse, zipfile, tarfile, tempfile, warnings, re, time, subprocess
warnings.simplefilter("ignore")
PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "127.0.0.1")
PASSWORD = os.environ.get("APP_PASSWORD", "")
WORKDIR = os.path.realpath(os.environ.get("WORKDIR", os.path.join(os.getcwd(), "workspace")))
os.makedirs(WORKDIR, exist_ok=True)
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
sha = lambda s: hashlib.sha256(s.encode()).digest()


def authed(h):
    if not PASSWORD:
        return True
    a = h.get("authorization", "")
    try:
        return a[:6].lower() == "basic " and hmac.compare_digest(
            sha(base64.b64decode(a[6:]).decode().split(":", 1)[1]), sha(PASSWORD))
    except Exception:
        return False


def safe(rel):
    p = os.path.realpath(os.path.join(WORKDIR, (rel or "").lstrip("/")))
    if p != WORKDIR and not p.startswith(WORKDIR + os.sep):
        raise ValueError("Invalid path")
    return p


def uniq(p):
    root, ext = os.path.splitext(p)
    n, q = 1, p
    while os.path.exists(q):
        n += 1
        q = f"{root} ({n}){ext}"
    return q


async def resp(w, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    elif isinstance(body, str):
        body = body.encode()
    head = f"HTTP/1.1 {code} X\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n"
    for k, v in (extra or {}).items():
        head += f"{k}: {v}\r\n"
    w.write(head.encode() + b"\r\n" + body)
    await w.drain()


# ---------- file operations (run in threads) ----------
def api_list(q):
    d = safe(q.get("dir"))
    ents = []
    for e in os.scandir(d):
        try:
            isd = e.is_dir()
            ents.append({"name": e.name, "dir": isd, "size": 0 if isd else e.stat().st_size})
        except OSError:
            pass
    ents.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    rel = os.path.relpath(d, WORKDIR)
    return {"dir": "" if rel == "." else rel, "entries": ents, "free": shutil.disk_usage(WORKDIR).free}


def child(j):
    n = j["name"].strip().replace("\\", "/")
    if not n or n in (".", ".."):
        raise ValueError("Invalid name")
    return safe(os.path.join(j.get("dir", ""), n))


def api_mkdir(j):
    os.makedirs(child(j))
    return {"ok": True}


def api_newfile(j):
    p = child(j)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "x").close()
    return {"ok": True}


def target(j):
    src, to = safe(j["path"]), j["to"].strip()
    if not to:
        raise ValueError("Invalid name")
    base = "" if to.startswith("/") else os.path.relpath(os.path.dirname(src), WORKDIR)
    dst = safe(os.path.join(base, to))
    if os.path.exists(dst):
        raise ValueError("Target already exists")
    if dst == src or dst.startswith(src + os.sep):
        raise ValueError("Cannot move or copy into itself")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    return src, dst


def api_rename(j):
    s, d = target(j)
    shutil.move(s, d)
    return {"ok": True}


def api_copy(j):
    s, d = target(j)
    shutil.copytree(s, d) if os.path.isdir(s) else shutil.copy2(s, d)
    return {"ok": True}


def api_delete(q):
    p = safe(q.get("path"))
    if p == WORKDIR:
        raise ValueError("Cannot delete the root folder")
    shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
    return {"ok": True}


def zip_to(fo, s):
    with zipfile.ZipFile(fo, "w", zipfile.ZIP_DEFLATED) as z:
        if os.path.isdir(s):
            top = os.path.dirname(s)
            for r_, ds, fs in os.walk(s):
                if not fs and not ds:
                    z.write(r_, os.path.relpath(r_, top) + "/")
                for n in fs:
                    f = os.path.join(r_, n)
                    try:
                        z.write(f, os.path.relpath(f, top))
                    except OSError:
                        pass
        else:
            z.write(s, os.path.basename(s))


def api_zip(j):
    s = safe(j["path"])
    out = uniq(s + ".zip")
    with open(out, "wb") as fo:
        zip_to(fo, s)
    return {"ok": True, "name": os.path.basename(out)}


def api_unzip(j):
    s = safe(j["path"])
    base, n = os.path.dirname(s), os.path.basename(s)
    stem = re.sub(r"(\.tar\.(gz|bz2|xz)|\.t(gz|bz2|xz)|\.tar|\.zip)$", "", n, flags=re.I) or n
    d = base if j.get("here") else uniq(os.path.join(base, stem))
    os.makedirs(d, exist_ok=True)
    inside = lambda name: (lambda t: t == d or t.startswith(d + os.sep))(os.path.realpath(os.path.join(d, name)))
    cnt = 0
    if zipfile.is_zipfile(s):
        with zipfile.ZipFile(s) as z:
            for i in z.infolist():
                if not inside(i.filename):
                    continue
                t = os.path.join(d, i.filename)
                if i.is_dir():
                    os.makedirs(t, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(t), exist_ok=True)
                with z.open(i) as a, open(t, "wb") as b:
                    shutil.copyfileobj(a, b)
                if i.external_attr >> 16:
                    os.chmod(t, (i.external_attr >> 16) & 0o777 or 0o644)
                cnt += 1
    elif tarfile.is_tarfile(s):
        with tarfile.open(s) as tf:
            for m in tf:
                if not inside(m.name) or not (m.isfile() or m.isdir()):
                    continue
                t = os.path.join(d, m.name)
                if m.isdir():
                    os.makedirs(t, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(t), exist_ok=True)
                with tf.extractfile(m) as a, open(t, "wb") as b:
                    shutil.copyfileobj(a, b)
                os.chmod(t, m.mode & 0o777 or 0o644)
                cnt += 1
    else:
        raise ValueError("Not a supported archive (zip, tar, tar.gz, tar.bz2, tar.xz)")
    return {"ok": True, "count": cnt, "dir": os.path.relpath(d, WORKDIR)}


def api_read(q):
    p = safe(q.get("path"))
    if os.path.getsize(p) > 1500000:
        raise ValueError("File too large to edit (max 1.5 MB)")
    try:
        return {"text": open(p, "rb").read().decode()}
    except UnicodeDecodeError:
        raise ValueError("Not a UTF-8 text file")


def api_save(q, body):
    p = safe(q.get("path"))
    tmp = p + ".part"
    with open(tmp, "wb") as f:
        f.write(body)
    if os.path.exists(p):
        shutil.copymode(p, tmp)
    os.replace(tmp, p)
    return {"ok": True}


def api_screen(q):
    o = subprocess.run(["tmux", "capture-pane", "-p", "-J", "-S", "-3000", "-t", "main"],
                       capture_output=True, text=True, timeout=5)
    if o.returncode:
        raise ValueError("No terminal session yet")
    return {"text": o.stdout.rstrip()}


POSTS = {"mkdir": api_mkdir, "newfile": api_newfile, "rename": api_rename,
         "copy": api_copy, "zip": api_zip, "unzip": api_unzip}


# ---------- websocket + pty ----------
def frame(op, data):
    n = len(data)
    h = struct.pack("!BB", 0x80 | op, n) if n < 126 else struct.pack("!BBH", 0x80 | op, 126, n) if n < 65536 \
        else struct.pack("!BBQ", 0x80 | op, 127, n)
    return h + data


async def read_frame(r):
    h = await r.readexactly(2)
    ln = h[1] & 0x7F
    if ln == 126:
        ln = struct.unpack("!H", await r.readexactly(2))[0]
    elif ln == 127:
        ln = struct.unpack("!Q", await r.readexactly(8))[0]
    mask = await r.readexactly(4) if h[1] & 0x80 else None
    d = await r.readexactly(ln)
    if mask and ln:
        d = (int.from_bytes(d, "big") ^ int.from_bytes((mask * (ln // 4 + 1))[:ln], "big")).to_bytes(ln, "big")
    return h[0] & 0x80, h[0] & 0xF, d


def set_size(fd, cols, rows):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(rows, 2), max(cols, 2), 0, 0))
    except OSError:
        pass


def spawn(cols, rows):
    tmux = shutil.which("tmux")
    shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
    argv = [tmux, "-u", "new-session", "-A", "-s", "main", "-c", WORKDIR, ";", "set", "-sg", "escape-time", "10", ";",
            "set", "-g", "mouse", "on", ";", "set", "-g", "history-limit", "50000", ";",
            "set", "-g", "status-style", "bg=#02140a,fg=#00ff66"] if tmux else [shell, "-l"]
    pid, fd = pty.fork()
    if pid == 0:
        try:
            set_size(0, cols, rows)
            os.chdir(WORKDIR)
            os.execvpe(argv[0], argv, dict(os.environ, TERM="xterm-256color", LANG=os.environ.get("LANG") or "C.UTF-8"))
        finally:
            os._exit(1)
    os.set_blocking(fd, False)
    return pid, fd


async def pty_write(fd, b):
    while b:
        try:
            b = b[os.write(fd, b):]
        except BlockingIOError:
            await asyncio.sleep(0.01)
        except OSError:
            return


async def ws_session(r, w, h, q):
    acc = base64.b64encode(hashlib.sha1((h.get("sec-websocket-key", "") + GUID).encode()).digest()).decode()
    w.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             "Sec-WebSocket-Accept: " + acc + "\r\n\r\n").encode())
    await w.drain()
    pid, fd = spawn(int(q.get("cols", 80)), int(q.get("rows", 24)))
    loop = asyncio.get_running_loop()
    closed, alive = asyncio.Event(), [True]

    def resume():
        if alive[0]:
            loop.add_reader(fd, on_read)

    def on_read():
        try:
            d = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            d = b""
        if not d:
            loop.remove_reader(fd)
            closed.set()
            return
        try:
            w.write(frame(2, d))
            if w.transport.get_write_buffer_size() > 1 << 20:  # slow phone: pause reading until it catches up
                loop.remove_reader(fd)
                loop.call_later(0.1, resume)
        except Exception:
            closed.set()

    loop.add_reader(fd, on_read)

    async def pinger():
        while True:
            await asyncio.sleep(25)
            w.write(frame(9, b""))

    async def client():
        buf = b""
        while True:
            fin, op, d = await read_frame(r)
            if op == 8:
                return
            if op == 9:
                w.write(frame(10, d))
                continue
            if op == 10:
                continue
            buf += d
            if not fin:
                continue
            m, buf = buf.decode("utf-8", "ignore"), b""
            if m[:1] == "0":
                await pty_write(fd, m[1:].encode())
            elif m[:1] == "1":
                c, _, rw = m[1:].partition(",")
                set_size(fd, int(c), int(rw))

    tasks = [asyncio.ensure_future(x) for x in (client(), closed.wait(), pinger())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        alive[0] = False
        for t in tasks:
            t.cancel()
        for f in (lambda: loop.remove_reader(fd), lambda: os.kill(pid, signal.SIGHUP), lambda: os.close(fd)):
            try:
                f()  # only the tmux client closes; the tmux session keeps running
            except Exception:
                pass
        loop.run_in_executor(None, reap, pid)


def reap(pid):
    for _ in range(50):
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
        except ChildProcessError:
            return
        time.sleep(0.1)


# ---------- http ----------
async def body(r, h, limit=8000000):
    n = int(h.get("content-length", 0) or 0)
    if n > limit:
        raise ValueError("Request too large")
    return await r.readexactly(n) if n else b""


async def handle(r, w):
    loop = asyncio.get_running_loop()
    run = lambda f, *a: loop.run_in_executor(None, f, *a)
    try:
        line = await r.readline()
        if not line:
            return
        method, tgt, _ = line.decode().split(" ", 2)
        h = {}
        while True:
            l = await r.readline()
            if l in (b"\r\n", b"\n", b""):
                break
            k, _, v = l.decode().partition(":")
            h[k.strip().lower()] = v.strip()
        u = urllib.parse.urlparse(tgt)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        path = u.path
        if path == "/health":
            return await resp(w, 200, "ok", "text/plain")
        if not authed(h):
            return await resp(w, 401, {"error": "Unauthorized"}, extra={"WWW-Authenticate": 'Basic realm="Cloud Termux"'})
        if path == "/ws" and h.get("upgrade", "").lower() == "websocket":
            return await ws_session(r, w, h, q)
        if path == "/":
            return await resp(w, 200, HTML, "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        try:
            if path == "/api/files" and method == "GET":
                return await resp(w, 200, await run(api_list, q))
            if path == "/api/files" and method == "DELETE":
                return await resp(w, 200, await run(api_delete, q))
            if path == "/api/read":
                return await resp(w, 200, await run(api_read, q))
            if path == "/api/screen":
                return await resp(w, 200, await run(api_screen, q))
            if path == "/api/save" and method == "PUT":
                return await resp(w, 200, await run(api_save, q, await body(r, h)))
            if path == "/api/upload" and method == "PUT":
                name = q.get("name", "").replace("\\", "/").strip("/")
                if not name:
                    raise ValueError("Missing file name")
                t = safe(os.path.join(os.path.relpath(safe(q.get("dir")), WORKDIR), name))
                os.makedirs(os.path.dirname(t), exist_ok=True)
                tmp, left, ok = t + ".part", int(h.get("content-length", 0) or 0), False
                try:
                    with open(tmp, "wb") as f:
                        while left > 0:
                            c = await r.read(min(262144, left))
                            if not c:
                                raise ConnectionError("Upload interrupted")
                            await run(f.write, c)
                            left -= len(c)
                    os.replace(tmp, t)
                    ok = True
                finally:
                    if not ok and os.path.exists(tmp):
                        os.remove(tmp)
                return await resp(w, 200, {"ok": True})
            if path == "/api/download" and method == "GET":
                p = safe(q.get("path"))
                if os.path.isdir(p):
                    f, fn = tempfile.TemporaryFile(), os.path.basename(p) + ".zip"
                    await run(zip_to, f, p)
                    size = f.tell()
                    f.seek(0)
                else:
                    if not os.path.isfile(p):
                        raise ValueError("File not found")
                    f, fn, size = open(p, "rb"), os.path.basename(p), os.path.getsize(p)
                ct = mimetypes.guess_type(fn)[0] or "application/octet-stream"
                w.write((f"HTTP/1.1 200 OK\r\nContent-Type: {ct}\r\nContent-Length: {size}\r\nConnection: close\r\n"
                         f"Content-Disposition: attachment; filename*=UTF-8''{urllib.parse.quote(fn)}\r\n\r\n").encode())
                with f:
                    while True:
                        c = f.read(262144)
                        if not c:
                            break
                        w.write(c)
                        await w.drain()
                return
            if method == "POST" and path[5:] in POSTS:
                j = json.loads(await body(r, h) or b"{}")
                return await resp(w, 200, await run(POSTS[path[5:]], j))
            return await resp(w, 404, {"error": "Not found"})
        except (ValueError, OSError, KeyError, zipfile.BadZipFile, tarfile.TarError, subprocess.SubprocessError) as e:
            return await resp(w, 400, {"error": f"Missing field {e}" if isinstance(e, KeyError) else str(e)})
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    except Exception as e:
        try:
            await resp(w, 500, {"error": str(e)})
        except Exception:
            pass
    finally:
        try:
            w.close()
        except Exception:
            pass


async def main():
    server = await asyncio.start_server(handle, HOST, PORT, limit=1 << 20)
    print(f"Cloud Termux running: http://localhost:{PORT}")
    print("Workspace:", WORKDIR, "| Password:", "ON" if PASSWORD else "OFF")
    if not shutil.which("tmux"):
        print("WARNING: tmux not found (pkg install tmux). Sessions will not persist without it.")
    async with server:
        await server.serve_forever()


HTML = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,interactive-widget=resizes-content">
<meta name="theme-color" content="#020a05"><title>Cloud Termux</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.css">
<style>
:root{--bg:#020a05;--p:#04140a;--l:#0c3a1c;--g:#2dff7a;--d:#4f9c6c;--e:#ff6b6b}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--g);font:14px ui-monospace,Menlo,Consolas,monospace;overflow:hidden}
button{font:inherit;color:var(--g);background:var(--p);border:1px solid var(--l);border-radius:6px;padding:8px 11px;touch-action:manipulation}
button:active,button.on{background:var(--g);color:#001a08}
input,textarea{font:inherit;color:var(--g);background:#000;border:1px solid var(--l);border-radius:6px;padding:9px}
:focus-visible{outline:2px solid var(--g);outline-offset:1px}
#app{display:flex;flex-direction:column;height:var(--vh,100%)}
header,.bar{display:flex;gap:6px;align-items:center;padding:6px;background:var(--p);border-bottom:1px solid var(--l)}
header{padding-top:max(6px,env(safe-area-inset-top))}
#st{flex:1;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.dot{width:9px;height:9px;border-radius:50%;background:var(--e);flex:none}.dot.ok{background:var(--g);box-shadow:0 0 8px var(--g)}
#term{flex:1;min-height:0;padding:4px}
#bar{display:none;gap:6px;padding:6px;background:var(--p);border-top:1px solid var(--l)}
#bar input{flex:1;min-width:0}
#keys{display:flex;gap:5px;overflow-x:auto;padding:6px;padding-bottom:max(6px,env(safe-area-inset-bottom));background:var(--p);border-top:1px solid var(--l)}
#keys button{flex:none;min-width:42px}
.ov{position:fixed;inset:0;display:none;flex-direction:column;background:var(--bg);z-index:5}.ov.open{display:flex}
.ov .bar{padding-top:max(6px,env(safe-area-inset-top));flex-wrap:wrap}
#cwd{padding:6px 8px;color:var(--d);font-size:12px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
#list{flex:1;overflow:auto}
.row{display:flex;align-items:center;gap:8px;padding:10px 8px;border-bottom:1px solid #07210f}
.n{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.n.d{font-weight:bold;color:#9dffc0}
.s{color:var(--d);font-size:12px}.row button{padding:4px 10px}
#prog{padding:8px;font-size:12px;color:var(--d);min-height:34px;display:flex;gap:8px;align-items:center}
#prog b{flex:1}
#edT{flex:1;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
#edA{flex:1;border-radius:0;border:0;resize:none;white-space:pre;overflow:auto}
#modal{position:fixed;inset:0;background:#000b;display:none;align-items:center;justify-content:center;z-index:9;padding:16px}
.box{width:100%;max-width:380px;max-height:90%;overflow:auto;background:var(--p);border:1px solid var(--l);border-radius:8px;padding:12px;display:flex;flex-direction:column;gap:8px}
.mt{color:var(--d);word-break:break-all}
#toast{position:fixed;left:8px;right:8px;bottom:70px;background:var(--g);color:#001a08;padding:8px 10px;border-radius:6px;opacity:0;pointer-events:none;transition:opacity .2s;z-index:20}
</style></head><body>
<div id="app">
 <header><span class="dot" id="dot"></span><span id="st">connecting</span>
  <button id="bFiles">Files</button><button id="bOut">Output</button><button id="bBar">Type bar</button></header>
 <div id="term"></div>
 <form id="bar" autocomplete="off"><input id="cmd" placeholder="Type here, Enter runs it" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" enterkeyhint="send"><button type="button" id="bSend">Send</button><button type="submit">Enter</button></form>
 <div id="keys"></div>
</div>
<div id="files" class="ov">
 <div class="bar"><button id="fBack">Back</button><button id="fUp">Up</button><button id="fUpload">Upload</button><button id="fDir">Folder</button><button id="fNew">New</button></div>
 <div id="cwd"></div><div id="list"></div><div id="prog"></div>
 <input id="pf" type="file" multiple hidden><input id="pd" type="file" webkitdirectory multiple hidden>
</div>
<div id="editor" class="ov">
 <div class="bar"><button id="edClose">Close</button><span id="edT"></span><button id="edCopy">Copy</button><button id="edSave">Save</button></div>
 <textarea id="edA" wrap="off" spellcheck="false" autocapitalize="off" autocorrect="off"></textarea>
</div>
<div id="modal"><div class="box"></div></div><div id="toast" role="status"></div>
<script src="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.js"></script>
<script>
const $=id=>document.getElementById(id);
const touch=matchMedia('(pointer:coarse)').matches;
let term,fit,ws,tries=0,cur='',ctrl=false,alt=false,chunks=[],raf=0,fs=touch?13:14;
let barOn=(()=>{try{const v=localStorage.getItem('bar');return v===null?touch:v==='1'}catch(e){return touch}})();
const toast=t=>{const e=$('toast');e.textContent=t;e.style.opacity=1;clearTimeout(toast.t);toast.t=setTimeout(()=>e.style.opacity=0,3500)};
const send=s=>{if(ws&&ws.readyState===1)ws.send(s)};
const sendIn=d=>send('0'+d);
function fitNow(){try{fit.fit();send('1'+term.cols+','+term.rows)}catch(e){}}
function setMod(k,v){if(k==='ctrl')ctrl=v;else alt=v;document.querySelector('[data-k="'+k+'"]').classList.toggle('on',v)}
function mod(d){if(ctrl&&d.length===1){const c=d.toUpperCase().charCodeAt(0);if(c>=64&&c<=95)d=String.fromCharCode(c-64);setMod('ctrl',false)}else if(alt){d='\x1b'+d;setMod('alt',false)}return d}

term=new Terminal({cursorBlink:true,fontSize:fs,scrollback:2000,fontFamily:'ui-monospace,Menlo,Consolas,monospace',
 theme:{background:'#020a05',foreground:'#b8ffd0',cursor:'#2dff7a',selectionBackground:'#19b85666',green:'#2dff7a',brightGreen:'#7dffa8'}});
fit=new FitAddon.FitAddon();term.loadAddon(fit);term.open($('term'));
term.onData(d=>sendIn(mod(d)));
$('term').addEventListener('click',()=>barOn?$('cmd').focus():term.focus());

function setBar(on,save){barOn=on;$('bar').style.display=on?'flex':'none';$('bBar').classList.toggle('on',on);
 term.textarea.readOnly=on;term.textarea.inputMode=on?'none':'';
 if(save)try{localStorage.setItem('bar',on?'1':'0')}catch(e){}
 setTimeout(fitNow,50)}
$('bBar').onclick=()=>setBar(!barOn,true);
const flush=()=>{const v=$('cmd').value;if(v){sendIn(v);$('cmd').value=''}};
$('bar').onsubmit=e=>{e.preventDefault();sendIn($('cmd').value+'\r');$('cmd').value='';$('cmd').focus()};
$('bSend').onclick=()=>{flush();$('cmd').focus()};
$('cmd').addEventListener('input',()=>{const v=$('cmd').value;if((ctrl||alt)&&v.length===1){sendIn(mod(v));$('cmd').value=''}});
$('cmd').addEventListener('keydown',e=>{const k={ArrowUp:'\x1b[A',ArrowDown:'\x1b[B',Tab:'\t'}[e.key];if(k){e.preventDefault();flush();sendIn(k)}});

const KEYS=[['Esc','\x1b'],['Tab','\t'],['Ctrl','ctrl'],['Alt','alt'],['↑','\x1b[A'],['↓','\x1b[B'],['←','\x1b[D'],['→','\x1b[C'],['Bksp','\x7f'],
 ['Home','\x1b[H'],['End','\x1b[F'],['PgUp','\x1b[5~'],['PgDn','\x1b[6~'],['|','|'],['/','/'],['-','-'],['~','~'],['Scroll','\x02['],['Paste','paste'],
 ['Ctrl+C','\x03'],['Ctrl+D','\x04'],['Ctrl+Z','\x1a'],['Ctrl+L','\x0c'],['A-','f-'],['A+','f+']];
KEYS.forEach(([l,v])=>{const b=document.createElement('button');b.textContent=l;if(v==='ctrl'||v==='alt')b.dataset.k=v;
 b.addEventListener('pointerdown',e=>e.preventDefault());
 b.onclick=async()=>{
  if(v==='ctrl')setMod('ctrl',!ctrl);else if(v==='alt')setMod('alt',!alt);
  else if(v==='f-'||v==='f+'){fs=Math.max(8,Math.min(28,fs+(v==='f+'?1:-1)));term.options.fontSize=fs;fitNow()}
  else if(v==='paste'){try{sendIn(await navigator.clipboard.readText())}catch(e){toast('Clipboard blocked. Long-press the type bar to paste.')}}
  else{flush();sendIn(v)}
  barOn?$('cmd').focus():term.focus()};
 $('keys').append(b)});

ws=null;
function connect(){
 if(ws&&ws.readyState<2)return;
 $('dot').className='dot';$('st').textContent='connecting';
 ws=new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws?cols='+term.cols+'&rows='+term.rows);
 ws.binaryType='arraybuffer';
 ws.onopen=()=>{tries=0;$('dot').className='dot ok';$('st').textContent='connected';term.reset();fitNow()};
 ws.onmessage=e=>{chunks.push(typeof e.data==='string'?new TextEncoder().encode(e.data):new Uint8Array(e.data));
  if(!raf)raf=requestAnimationFrame(()=>{raf=0;let n=0;for(const c of chunks)n+=c.length;const b=new Uint8Array(n);let o=0;for(const c of chunks){b.set(c,o);o+=c.length}chunks=[];term.write(b)})};
 ws.onclose=()=>{$('dot').className='dot';$('st').textContent='reconnecting';setTimeout(connect,Math.min(1000*2**tries++,8000))};
}
const vv=window.visualViewport;
const vp=()=>{document.documentElement.style.setProperty('--vh',(vv?vv.height:innerHeight)+'px');scrollTo(0,0);fitNow()};
if(vv){vv.addEventListener('resize',vp);vv.addEventListener('scroll',vp)}addEventListener('resize',vp);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)connect()});addEventListener('online',connect);
setBar(barOn,false);fitNow();connect();

/* ---------- dialogs ---------- */
function modal(title,val,items){return new Promise(res=>{const m=$('modal'),b=m.firstElementChild;b.innerHTML='';
 const h=document.createElement('div');h.className='mt';h.textContent=title;b.append(h);let inp;
 const done=v=>{m.style.display='none';res(v)};
 const add=(l,f)=>{const x=document.createElement('button');x.textContent=l;x.onclick=f;b.append(x)};
 if(val!==null){inp=document.createElement('input');inp.value=val;inp.autocapitalize='off';inp.spellcheck=false;
  inp.onkeydown=e=>{if(e.key==='Enter')done({v:'ok',text:inp.value})};b.append(inp)}
 (items||[]).forEach(([l,v])=>add(l,()=>done({v})));
 if(val!==null)add('OK',()=>done({v:'ok',text:inp.value}));
 add('Cancel',()=>done(null));m.style.display='flex';if(inp){inp.focus();inp.select()}})}

/* ---------- files ---------- */
const fmt=n=>n>1048576?(n/1048576).toFixed(1)+' MB':n>1024?(n/1024).toFixed(1)+' KB':n+' B';
const J=(u,b,m)=>fetch(u,{method:m||'POST',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined}).then(async r=>{const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||'Request failed');return j});
const run=async f=>{try{return await f()}catch(e){toast(e.message)}};
async function op(f,m){const j=await run(f);if(j)toast(typeof m==='function'?m(j):m);load(cur)}
async function load(d){const j=await run(()=>J('/api/files?dir='+encodeURIComponent(d),0,'GET'));if(!j)return;cur=j.dir;
 $('cwd').textContent='/workspace/'+cur+'   free: '+fmt(j.free);const l=$('list');l.innerHTML='';if(!j.entries.length)l.textContent=' Empty folder';
 for(const en of j.entries){const p=(cur?cur+'/':'')+en.name,row=document.createElement('div');row.className='row';
  const n=document.createElement('div');n.className='n'+(en.dir?' d':'');n.textContent=en.name+(en.dir?'/':'');n.onclick=()=>en.dir?load(p):actions(en,p);
  const s=document.createElement('span');s.className='s';s.textContent=en.dir?'':fmt(en.size);
  const b=document.createElement('button');b.textContent='...';b.onclick=()=>actions(en,p);row.append(n,s,b);l.append(row)}}
async function actions(en,p){
 const arc=/\.(zip|tar|tar\.gz|tgz|tar\.bz2|tbz2|tar\.xz|txz)$/i.test(en.name),q=encodeURIComponent(p);
 const r=await modal(en.name,null,[[en.dir?'Open':'Edit',en.dir?'open':'edit'],['Download'+(en.dir?' as zip':''),'dl'],
  ...(arc?[['Extract to folder','x1'],['Extract here','x2']]:[]),['Rename / move','mv'],['Copy','cp'],['Zip','zip'],['Delete','rm']]);
 if(!r)return;const v=r.v;
 if(v==='open')return load(p);
 if(v==='edit'){const j=await run(()=>J('/api/read?path='+q,0,'GET'));if(j)openEd(p,j.text,p);return}
 if(v==='dl'){location.href='/api/download?path='+q;return}
 if(v==='rm'){if(await modal('Delete '+en.name+' ?',null,[['Yes, delete','y']]))op(()=>J('/api/files?path='+q,0,'DELETE'),'Deleted');return}
 if(v==='zip')return op(()=>J('/api/zip',{path:p}),j=>'Created '+j.name);
 if(v==='x1'||v==='x2')return op(()=>J('/api/unzip',{path:p,here:v==='x2'}),j=>'Extracted '+j.count+' files');
 const n=await modal(v==='mv'?'Rename or move to (use / for folders)':'Copy to',v==='mv'?en.name:en.name.replace(/(\.[^.]*)?$/,' (copy)$1'));
 if(n&&n.text.trim())op(()=>J(v==='mv'?'/api/rename':'/api/copy',{path:p,to:n.text}),v==='mv'?'Renamed':'Copied')}
$('bFiles').onclick=()=>{$('files').classList.add('open');load(cur)};
$('fBack').onclick=()=>{$('files').classList.remove('open')};
$('fUp').onclick=()=>load(cur.split('/').slice(0,-1).join('/'));
$('fUpload').onclick=()=>$('pf').click();$('fDir').onclick=()=>$('pd').click();if(touch)$('fDir').style.display='none';
$('fNew').onclick=async()=>{const r=await modal('Create',null,[['New file','f'],['New folder','d']]);if(!r)return;
 const n=await modal(r.v==='f'?'New file name':'New folder name','');if(n&&n.text.trim())op(()=>J(r.v==='f'?'/api/newfile':'/api/mkdir',{dir:cur,name:n.text}),'Created')};
let uq=[],busy=false,xhr;
function enqueue(fl){for(const f of fl)uq.push(f);if(!busy)pump()}
async function pump(){busy=true;while(uq.length)await up(uq.shift());busy=false;$('prog').textContent='';load(cur)}
function up(f){return new Promise(res=>{const name=f.webkitRelativePath||f.name,x=xhr=new XMLHttpRequest(),t0=Date.now(),pr=$('prog');
 x.open('PUT','/api/upload?dir='+encodeURIComponent(cur)+'&name='+encodeURIComponent(name));
 const show=t=>{pr.innerHTML='';const b=document.createElement('b');b.textContent=t;const c=document.createElement('button');c.textContent='Cancel';c.onclick=()=>{uq=[];x.abort()};pr.append(b,c)};
 show(name+' 0%');
 x.upload.onprogress=e=>{if(e.lengthComputable)show(name+' '+Math.round(e.loaded/e.total*100)+'%  '+fmt(e.loaded/((Date.now()-t0)/1000||1))+'/s  ('+uq.length+' queued)')};
 x.onload=()=>{if(x.status!==200)toast('Upload failed: '+name);res()};
 x.onerror=()=>{toast('Network error, upload stopped');uq=[];res()};x.onabort=()=>{toast('Upload cancelled');res()};x.send(f)})}
$('pf').onchange=e=>{enqueue([...e.target.files]);e.target.value=''};$('pd').onchange=e=>{enqueue([...e.target.files]);e.target.value=''};
$('files').ondragover=e=>e.preventDefault();$('files').ondrop=e=>{e.preventDefault();enqueue([...e.dataTransfer.files])};

/* ---------- editor / output viewer ---------- */
let edPath=null;
function openEd(title,text,path){edPath=path;$('edT').textContent=title;$('edA').value=text;$('edA').readOnly=!path;$('edSave').style.display=path?'':'none';$('editor').classList.add('open')}
$('edClose').onclick=()=>$('editor').classList.remove('open');
$('edSave').onclick=()=>run(async()=>{const r=await fetch('/api/save?path='+encodeURIComponent(edPath),{method:'PUT',body:$('edA').value});if(!r.ok)throw new Error((await r.json()).error);toast('Saved')});
$('edCopy').onclick=()=>navigator.clipboard.writeText($('edA').value).then(()=>toast('Copied'),()=>{$('edA').select();toast('Select and copy manually')});
$('edA').addEventListener('keydown',e=>{if(e.key==='Tab'){e.preventDefault();document.execCommand('insertText',false,'    ')}if((e.ctrlKey||e.metaKey)&&e.key==='s'){e.preventDefault();$('edSave').click()}});
$('bOut').onclick=async()=>{const j=await run(()=>J('/api/screen',0,'GET'));if(j){openEd('Terminal output',j.text,null);$('edA').scrollTop=$('edA').scrollHeight}};
</script></body></html>

"""

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
