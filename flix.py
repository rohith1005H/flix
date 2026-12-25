#!/usr/bin/env python3
"""Flix: Netflix-style browser for your local movies/series. Plays in VLC.

    flix [DIR ...]      # default: ~/Downloads/Movies. Runs in the background; already running? Just opens the window.
    flix --test         # run the self-check
"""
import base64, hashlib, html, json, os, re, secrets, shutil, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 4242
os.environ['PATH'] += os.pathsep + str(Path.home() / '.local' / 'bin')  # subliminal, when started from the desktop
VLC_PORT = 4243  # VLC's own web control, so Flix can see what's playing and where
VIDEO = {'.mkv', '.mp4', '.avi', '.webm', '.mov', '.m4v', '.wmv', '.ts'}
POSTERS = ('poster.jpg', 'folder.jpg', 'cover.jpg', 'poster.png')
CACHE = Path.home() / '.cache' / 'flix'
HIST = CACHE / 'history.json'
NAMES = CACHE / 'shows.json'
EP_RE = re.compile(r'\b[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})(?:-?[Ee](\d{1,3}))*')  # group 3: S02E01E02 holds up to E02
YEAR_RE = re.compile(r'\b(19\d\d|20\d\d)\b')
JUNK_RE = re.compile(r'\b(2160p|1080p|720p|480p|4k|uhd|blu-?ray|brrip|bdrip|web-?dl|webrip|hdrip|dvdrip|hdtv|'
                     r'x264|x265|h\.?26[45]|hevc|10bit|remux|proper|repack)\b', re.I)


def clean(name):
    """'www.Site.org - Pi.1998.1080p.BluRay' -> 'Pi (1998)'"""
    name = re.sub(r'^www\.\S+\s+-\s+', '', name.strip())
    name = re.sub(r'[._]+', ' ', name)
    junk = JUNK_RE.search(name)
    head = name[:junk.start()] if junk else name
    years = [m for m in YEAR_RE.finditer(head) if m.start() > 0]  # a leading year is the title ("2001 ...")
    if years:
        head = f"{head[:years[-1].start()].strip(' -([')} ({years[-1].group()})"
    return re.sub(r'\s+', ' ', head).strip(' -([') or name


def hid(s):
    return hashlib.sha1(s.encode(errors='surrogateescape')).hexdigest()[:12]  # torrent names aren't always UTF-8


def settled(p):
    """A video's mtime once it has fully arrived, else None. qBittorrent gives a file its final name and size within a
    second and leaves holes for the pieces it still needs, so look for holes, not growth. A plain copy has no holes,
    but was written to moments ago."""
    try:
        with open(p, 'rb') as f:
            st = os.fstat(f.fileno())
            if f.seek(0, os.SEEK_HOLE) == st.st_size and abs(time.time() - st.st_mtime) > 5:
                return st.st_mtime
    except OSError:  # empty, a folder, or deleted just now
        pass


def scan(roots):
    movies, shows = {}, {}
    for root in roots:
        for p in sorted(Path(root).expanduser().rglob('*')):
            if p.suffix.lower() not in VIDEO or (added := settled(p)) is None:
                continue
            vid = hid(str(p))
            m = EP_RE.search(p.stem)
            if m:
                name = clean(p.stem[:m.start()]) or clean(p.parent.name)
                s = shows.setdefault(name.lower(), {'id': 's' + hid(name.lower()), 'title': name, 'added': 0, 'eps': []})
                s['eps'].append({'id': vid, 's': int(m[1]), 'e': int(m[2]), 'to': int(m[3] or m[2]), 'path': str(p)})
                s['added'] = max(s['added'], added)
            else:
                movies[vid] = {'id': vid, 'title': clean(p.stem), 'added': added, 'path': str(p)}
    for s in shows.values():
        s['eps'].sort(key=lambda e: (e['s'], e['e']))
    return movies, {s['id']: s for s in shows.values()}


ROOTS = sys.argv[1:] or ['~/Downloads/Movies']
MOVIES, SHOWS, EPS = {}, {}, {}
LOCK, FF = threading.Lock(), threading.Semaphore(3)  # max 3 ffmpeg at once
PLAYER, NOW = None, {}
TRIED = {}  # what we looked up online, and when


def reindex():
    global MOVIES, SHOWS, EPS
    MOVIES, SHOWS = scan(ROOTS)
    EPS = {e['id']: (s, i) for s in SHOWS.values() for i, e in enumerate(s['eps'])}


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def dump(path, data):
    tmp = path.with_suffix('.tmp')  # swap in one step: a crash mid-write must not cost you your history
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


INFO = load(NAMES)  # show id -> plot, and per episode its name and plot


def history():
    """{video id: {pos, len, ts}}: where you stopped in everything you have played."""
    return {v.get('ep') or k: v for k, v in load(HIST).items()}  # first version: one entry per show, naming an episode


def watched(r):
    """How much of a video you have seen, 0 to 1.
    ponytail: last 5% = credits = finished; per-title credit markers would be exact"""
    p = r['pos'] / r['len'] if r and r['len'] else 0
    return p if p < 0.95 else 1


def spot(r):
    """Seconds into a video to pick it up again."""
    return r['pos'] if r and watched(r) < 1 else 0


def resume(title, h):
    """Where to continue a movie or show: the last thing you played, or the episode after it if you finished that.
    None = never started, or nothing left (until the next season lands in the folder)."""
    vids = [v['id'] for v in title.get('eps', [title])]
    last = max((v for v in vids if v in h), key=lambda v: h[v]['ts'], default=None)
    i = vids.index(last) + (watched(h[last]) == 1) if last else len(vids)
    if i == len(vids):
        return None
    r = h.get(vids[i], {'len': 0})
    return {'ep': vids[i], 'i': i, 'pos': spot(h.get(vids[i])), 'len': r['len'], 'last': last, 'ts': h[last]['ts'],
            'hidden': h[last].get('hidden') == h[last]['ts']}


def library():
    reindex()
    h = history()
    video = lambda v: {**{k: x for k, x in v.items() if k != 'path'}, 'seen': round(watched(h.get(v['id'])), 2)}
    shows = []
    for s in SHOWS.values():
        known, eps = INFO.get(s['id'], {}), []
        for e in s['eps']:
            parts = [p for n in range(e['e'], e['to'] + 1) if (p := known.get('eps', {}).get(f'{e["s"]}x{n}'))]
            eps.append({**video(e), 'name': ' / '.join(p[0] for p in parts), 'plot': ' '.join(p[1] for p in parts)})
        shows.append({**s, 'plot': known.get('plot', ''), 'eps': eps})
    recent = [{'id': t['id'], **r} for t in (*MOVIES.values(), *SHOWS.values()) if (r := resume(t, h))]
    return {'movies': [video(m) for m in MOVIES.values()], 'shows': shows, 'recent': sorted(recent, key=lambda r: -r['ts'])}


def thumb(vid):
    """Poster file if the folder has one, else a frame grabbed by ffmpeg (cached)."""
    if vid not in MOVIES and vid not in SHOWS and vid not in EPS:
        reindex()
    if vid in MOVIES:
        path = MOVIES[vid]['path']
        for name in POSTERS:
            if (Path(path).parent / name).exists():
                return Path(path).parent / name
    elif vid in SHOWS:
        path = SHOWS[vid]['eps'][0]['path']
    elif vid in EPS:
        s, i = EPS[vid]
        path = s['eps'][i]['path']
    else:
        return None
    out = CACHE / f'{hid(path)}.jpg'
    if not out.exists():
        tmp = CACHE / f'{hid(path)}.{threading.get_ident()}.jpg'
        with FF:
            for ss in ('300', '600', '30', '0'):  # 5 min in skips intros; the rest is for black frames and short files
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-ss', ss, '-i', path, '-frames:v', '1',
                                '-vf', 'scale=960:-2', '-q:v', '4', '-y', str(tmp)], timeout=60)
                if tmp.exists() and tmp.stat().st_size > 5000:  # a black frame is 3-4 KB, the darkest real one was 9
                    break
        if tmp.exists() and tmp.stat().st_size:
            os.replace(tmp, out)
    return out if out.exists() else None


def find_sub(path):
    """RARBG-style Subs/<episode>/N_English.srt; VLC finds same-folder subs by itself."""
    p = Path(path)
    subs = sorted((p.parent / 'Subs' / p.stem).glob('*.srt'))
    return next((s for s in subs if 'eng' in s.name.lower()), subs[0] if subs else None)


def has_subs(path):
    """English subs already there: RARBG Subs/ folder, a sidecar file, or a track inside the video."""
    p = Path(path)
    if find_sub(path) or any(f.name.startswith(p.stem) and f.suffix.lower() in ('.srt', '.ass', '.ssa', '.sub', '.vtt')
                             for f in p.parent.iterdir()):
        return True
    langs = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 's', '-show_entries', 'stream_tags=language',
                            '-of', 'csv=p=0', path], capture_output=True, text=True).stdout.splitlines()
    return any(lang.strip() in ('eng', 'en', 'und', '') for lang in langs)  # untagged tracks count as English


def due(key):
    """True at most once a day per key, so we don't keep asking a site for something it doesn't have."""
    if time.time() - TRIED.get(key, 0) < 86400:
        return False
    TRIED[key] = time.time()
    return True


def describe(s):
    """Episode names and plots from TVmaze (free, no key), kept on disk. Without them the page says "Episode 5"."""
    known = INFO.get(s['id'], {}).get('eps', {})
    if all(known.get(f'{e["s"]}x{e["e"]}', ['', ''])[1] for e in s['eps']) or not due(s['id']):
        return  # nothing missing (a show still on air lists its next episodes as TBA, so look again until there's a plot)
    name, _, year = s['title'].partition(' (')
    norm = lambda t: re.sub(r'\W', '', t.casefold())
    text = lambda t: html.unescape(re.sub(r'<[^>]+>', '', t or '')).strip()
    query = urllib.parse.urlencode({'q': name, 'embed': 'episodes'})
    try:
        d = json.load(urllib.request.urlopen(f'https://api.tvmaze.com/singlesearch/shows?{query}', timeout=10))
        if norm(d['name']) != norm(name) or not (d['premiered'] or '').startswith(year[:4]):
            return  # it always answers with something ("Test Show" gives "Best Shot"); no names beat wrong names
        INFO[s['id']] = {'plot': text(d['summary']), 'eps': {
            f'{e["season"]}x{e["number"]}': [text(e['name']), text(e['summary'])] for e in d['_embedded']['episodes']}}
        dump(NAMES, INFO)
    except Exception:  # offline, or an odd reply: names are a nicety, never worth stopping for
        pass


def fetch_subs(paths):
    """Download English subs (as <video>.en.srt) for files that have none, synced to the audio.
    ponytail: free OpenSubtitles accounts get ~20 downloads/day; a big sub-less library fills in over days."""
    for path in paths:
        if not due(path):
            continue
        try:
            if not shutil.which('subliminal') or has_subs(path):
                continue
            subprocess.run(['subliminal', 'download', '-l', 'en', path], capture_output=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):  # OSError: the file was deleted meanwhile
            continue
        srt = Path(path).with_name(Path(path).stem + '.en.srt')
        if srt.exists():
            sync_sub(path, srt)
            add_live_sub(path, srt)


def sync_sub(path, srt):
    """Downloaded subs are often for a different cut: shift them to match this file's audio (~30s per movie)."""
    if not shutil.which('ffsubsync'):
        return
    tmp = srt.with_suffix('.synced.srt')
    try:
        subprocess.run(['ffsubsync', path, '-i', str(srt), '-o', str(tmp)], capture_output=True, timeout=900)
    except subprocess.TimeoutExpired:
        return
    if tmp.exists() and tmp.stat().st_size:
        os.replace(tmp, srt)


def vlc(query=''):
    """Talk to the VLC that Flix launched (its HTTP interface)."""
    auth = base64.b64encode(f':{NOW.get("pw", "")}'.encode()).decode()
    url = f'http://127.0.0.1:{VLC_PORT}/requests/status.json' + (f'?{query}' if query else '')
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={'Authorization': f'Basic {auth}'}),
                                                timeout=2))
    except Exception:  # still starting, or closed mid-answer; must never stop watch(), which remembers your place
        return None


def info(st):
    return (st or {}).get('information', {}).get('category', {})


def add_live_sub(path, srt):
    """Subs arrived while this file is already playing: load them into VLC and switch them on."""
    sub_ids = lambda st: {int(k.split()[-1]) for k, v in info(st).items() if k.startswith('Stream ') and v.get('Type') == 'Subtitle'}
    st = vlc()
    if info(st).get('meta', {}).get('filename') != Path(path).name:
        return  # not on screen right now; VLC will find the .srt next time it opens this file
    before = sub_ids(st)
    vlc('command=addsubtitle&val=' + urllib.parse.quote(str(srt), safe=''))  # a plain path; file:// URIs are ignored
    time.sleep(1)
    if new := sub_ids(vlc()) - before:
        vlc(f'command=subtitle_track&val={max(new)}')


def save(vid, **new):
    with LOCK:
        h = history()
        h[vid] = {'len': 0, **h.get(vid, {}), **new}
        dump(HIST, h)


def dismiss(tid):
    """Take a title off Continue Watching. It keeps your place, and playing it again brings it back."""
    t, h = MOVIES.get(tid) or SHOWS.get(tid), history()
    if not t or not (r := resume(t, h)):
        return False
    save(r['last'], hidden=r['ts'])
    return True


def play(vid):
    global PLAYER, NOW
    if vid not in MOVIES and vid not in SHOWS and vid not in EPS:
        reindex()
    h = history()
    if vid in MOVIES:
        items = [MOVIES[vid]]
    elif vid in EPS:
        s, i = EPS[vid]
        items = s['eps'][i:]  # queue the rest of the show
    elif vid in SHOWS:  # show card / Resume button: pick up where you were
        items = SHOWS[vid]['eps'][(resume(SHOWS[vid], h) or {'i': 0})['i']:]
    else:
        return False
    args = []
    for v in items:
        args.append(v['path'])
        if (pos := spot(h.get(v['id']))) > 10:
            args.append(f':start-time={pos - 5}')  # back up 5s so you get your bearings
        if sub := find_sub(v['path']):
            args.append(f':sub-file={sub}')
    if PLAYER and PLAYER.poll() is None:
        PLAYER.terminate()  # one title at a time
    NOW = {'ids': {Path(v['path']).name: v['id'] for v in items}, 'paths': [v['path'] for v in items],
           'pw': secrets.token_hex(8)}
    PLAYER = subprocess.Popen(['vlc', '--fullscreen', '--play-and-exit', '--qt-continue=0',  # Flix does resume, not VLC
                               '--sub-language=eng,en',  # turn on English subtitle tracks
                               '--extraintf=http', '--http-host=127.0.0.1', f'--http-port={VLC_PORT}',
                               f'--http-password={NOW["pw"]}', *args],
                              start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    save(items[0]['id'], pos=spot(h.get(items[0]['id'])), ts=time.time())
    return True


def watch():
    """Every 5s ask VLC which file is playing and how far in. That is what Resume uses."""
    seen = None
    while True:
        time.sleep(5)
        now, player = NOW, PLAYER
        if not player or player.poll() is not None or not (st := vlc()):
            continue
        name = info(st).get('meta', {}).get('filename')
        pos, length = st.get('time', 0), st.get('length', 0)
        if name not in now['ids'] or length <= 0:
            continue
        if (now['pw'], name) != seen:  # a new file started: make sure it (and the next one) has subtitles
            seen = (now['pw'], name)
            i = [Path(p).name for p in now['paths']].index(name)
            threading.Thread(target=fetch_subs, args=(now['paths'][i:i + 2],), daemon=True).start()
        if pos >= 10:  # VLC says 0 for a moment before it jumps to the saved spot
            save(now['ids'][name], pos=pos, len=length, ts=time.time())


def chores():
    """Always running, window open or not: episode names and subtitles for whatever is new in the library."""
    while True:
        reindex()
        for s in SHOWS.values():
            describe(s)
        fetch_subs([v['path'] for t in (*MOVIES.values(), *SHOWS.values()) for v in t.get('eps', [t])])
        time.sleep(5)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body=b'', ctype='text/plain'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if ctype.startswith('image'):
            self.send_header('Cache-Control', 'max-age=86400')
        self.end_headers()
        self.wfile.write(body)

    def local(self):  # Host: blocks DNS-rebinding pages. Origin: other sites can't make Flix play or remove things.
        ok = (f'127.0.0.1:{PORT}', f'localhost:{PORT}')
        origin = self.headers.get('Origin')
        return self.headers.get('Host', '') in ok and (origin is None or origin in [f'http://{h}' for h in ok])

    def do_GET(self):
        if not self.local():
            return self.reply(403)
        if self.path == '/':
            return self.reply(200, PAGE.encode(), 'text/html; charset=utf-8')
        if self.path == '/api/library':
            return self.reply(200, json.dumps(library()).encode(), 'application/json')
        if self.path.startswith('/thumb/') and (f := thumb(self.path[7:])):
            return self.reply(200, f.read_bytes(), 'image/png' if f.suffix == '.png' else 'image/jpeg')
        self.reply(404)

    def do_POST(self):
        if not self.local():
            return self.reply(403)
        act, _, vid = self.path[1:].partition('/')
        do = {'play': play, 'dismiss': dismiss}.get(act)
        self.reply(204 if do and do(vid) else 404)


PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Flix</title>
<link rel="icon" href='data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="%23141414"/><path d="M22 12h24v9H32v8h12v9H32v14H22z" fill="%23e50914"/></svg>'>
<style>
:root{--bg:#141414;--fg:#e5e5e5;--dim:#999;--red:#e50914}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;padding:0}
header{position:fixed;inset:0 0 auto;z-index:5;display:flex;align-items:center;gap:24px;padding:16px 4%;
  background:linear-gradient(#000c,#0000);transition:background .3s}
header.solid{background:var(--bg)}
.logo{color:var(--red);font-weight:900;font-size:28px;letter-spacing:1px}
#q{margin-left:auto;background:#000a;border:1px solid #fff6;color:#fff;padding:7px 12px;width:min(260px,45vw)}
.hero{height:72vh;min-height:380px;background:center/cover;position:relative;display:flex;align-items:flex-end;padding:0 4% 12vh}
.hero::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,#000c,#0000 60%),linear-gradient(0deg,var(--bg),#0000 40%)}
.hero>div{position:relative;z-index:1;max-width:640px}
.hero h1{font-size:clamp(32px,5vw,60px);margin:0 0 16px;line-height:1.05;text-shadow:0 2px 8px #000}
.btn{display:inline-flex;align-items:center;gap:8px;padding:9px 24px;border-radius:4px;font-weight:700;font-size:17px;margin-right:8px}
.btn.play{background:#fff;color:#000}.btn.more{background:#6d6d6eb3;color:#fff}.btn:hover{opacity:.8}
main{margin-top:-8vh;position:relative;z-index:2;padding-bottom:48px}
section{margin:0 0 28px}h2{font-size:19px;margin:0 4% 8px}
.row{display:flex;gap:6px;overflow-x:auto;padding:12px 4% 20px;scroll-snap-type:x mandatory;scroll-padding:0 4%;scrollbar-width:none}
.rail{position:relative}
.nav{position:absolute;top:12px;bottom:20px;z-index:4;width:4%;min-width:40px;background:#000b;color:#fff;font-size:44px;opacity:.6;transition:opacity .2s}
.prev{left:0}.next{right:0}.rail:hover .nav,.nav:focus-visible{opacity:1}
.cell{flex:0 0 clamp(180px,22vw,290px);position:relative;scroll-snap-align:start}
.card{width:100%;aspect-ratio:16/9;position:relative;border-radius:4px;overflow:hidden;
  background:#222;transition:transform .2s}
.card:hover,.card:focus-visible{transform:scale(1.08);z-index:3;outline:2px solid #fff}
.rm{position:absolute;top:6px;left:6px;z-index:4;width:28px;height:28px;border-radius:50%;background:#000c;opacity:0}
.cell:hover .rm,.rm:focus-visible{opacity:1}
.card img,.ep img{width:100%;height:100%;object-fit:cover;display:block}
.card .t{position:absolute;inset:auto 0 0;padding:24px 10px 8px;text-align:left;font-weight:600;
  background:linear-gradient(#0000,#000d)}
.bar{position:absolute;inset:auto 0 0;height:4px;background:#fff5}.bar::after{content:"";display:block;height:100%;width:var(--p);background:var(--red)}
.badge{position:absolute;top:6px;right:6px;background:var(--red);font-size:12px;font-weight:700;padding:2px 6px;border-radius:3px}
dialog{background:#181818;color:var(--fg);border:0;border-radius:8px;padding:0;width:min(860px,94vw);max-height:90vh}
dialog::backdrop{background:#000b}
.mhero{aspect-ratio:16/7;background:center/cover;position:relative;display:flex;align-items:flex-end;padding:24px}
.mhero::after{content:"";position:absolute;inset:0;background:linear-gradient(0deg,#181818,#0000 60%)}
.mhero>*{position:relative;z-index:1}.mhero h1{margin:0 16px 0 0;font-size:32px}
.x{position:absolute;top:12px;right:12px;z-index:2;width:36px;height:36px;border-radius:50%;background:#181818;font-size:18px}
.about{margin:8px 24px;max-width:75ch}
.tabs{display:flex;gap:8px;padding:8px 24px;flex-wrap:wrap}
.tab{padding:6px 14px;border:1px solid #555;border-radius:4px}.tab.on{background:#fff;color:#000;border-color:#fff}
.eps{padding:8px 24px 24px}
.ep{display:grid;grid-template-columns:44px 160px 1fr;gap:16px;align-items:center;width:100%;padding:14px;
  border-bottom:1px solid #333;text-align:left;border-radius:4px}
.ep:hover,.ep:focus-visible{background:#2a2a2a}.ep.last{background:#2a1416}
.ep span{font-size:22px;color:var(--dim);text-align:center}.pic{position:relative;aspect-ratio:16/9;border-radius:4px;overflow:hidden;background:#222}
.ep small{display:block;color:var(--red);font-weight:700}
.ep p,.about{color:#bbb;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:3;overflow:hidden}
.ep p{margin:4px 0 0;font-size:13px}.src{color:var(--dim);font-size:12px}
#toast{position:fixed;bottom:24px;left:50%;translate:-50%;background:#fff;color:#000;padding:10px 20px;border-radius:4px;
  font-weight:600;opacity:0;transition:opacity .3s;pointer-events:none;z-index:9}
.empty{padding:30vh 4%;text-align:center;color:var(--dim)}
@media (max-width:600px){.ep{grid-template-columns:36px 110px 1fr;gap:10px}}
</style></head><body>
<header><span class="logo">FLIX</span><input id="q" type="search" placeholder="Search" aria-label="Search"></header>
<div class="hero" id="hero" hidden></div><main id="rows"></main><p class="empty" hidden>Nothing here.</p>
<dialog id="modal"></dialog><div id="toast"></div>
<script>
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
let L, raw, byId = {}, cur, season, hero;
const num = e => e.to > e.e ? `${e.e}–${e.to}` : e.e;
const where = r => [byId[r.ep].show && `S${byId[r.ep].s} E${num(byId[r.ep])}`,
  r.pos && r.len && `${Math.max(1, Math.round((r.len - r.pos) / 60))}m left`].filter(Boolean).join(' · ');
const go = it => { const r = L.recent.find(r => r.id === it.id); return r ? `${r.pos ? 'Resume' : 'Play'} ${where(r)}` : 'Play'; };

async function load() {
  const r = await fetch('/api/library').catch(() => ({}));  // Flix stopped: keep what's on screen
  const text = r.ok ? await r.text() : raw;
  if (text === raw) return;
  L = JSON.parse(text); byId = {};
  L.movies.forEach(m => byId[m.id] = m);
  L.shows.forEach(s => { byId[s.id] = s; s.eps.forEach(e => byId[e.id] = {...e, show: s}); });
  render();
  raw = text;
}

// Touch the page only where it changed, so a background refresh never moves your scroll position or focus.
function put(el, html) {
  if (el.html === html) return;
  const id = el.contains(document.activeElement) && document.activeElement.dataset.id;
  el.innerHTML = el.html = html;
  if (id) el.querySelector(`[data-id="${id}"]`)?.focus({preventScroll: true});
}

const bar = p => p ? `<i class="bar" role="img" aria-label="${Math.round(p * 100)}% watched" style="--p:${Math.round(p * 100)}%"></i>` : '';
const card = (it, badge = '', extra = '', attr = '') =>
  `<div class="cell"><button class="card" data-id="${it.id}" ${attr}><img loading="lazy" src="/thumb/${it.id}" alt="">` +
  `<span class="t">${esc(it.title)}</span>${badge ? `<span class="badge">${badge}</span>` : ''}${bar(it.seen)}</button>${extra}</div>`;
$('#rows').innerHTML = ['Continue Watching', 'Recently Added', 'Series', 'Movies']
  .map(name => `<section hidden><h2>${name}</h2><div class="rail"><button class="nav prev" aria-label="Scroll ${name} left" hidden>‹</button>` +
    `<div class="row"></div><button class="nav next" aria-label="Scroll ${name} right" hidden>›</button></div></section>`).join('');
// Arrows show only when there's more to see that way.
const arrows = r => { r.previousElementSibling.hidden = r.scrollLeft < 5; r.nextElementSibling.hidden = r.scrollLeft + r.clientWidth > r.scrollWidth - 5; };
document.querySelectorAll('.row').forEach(r => r.addEventListener('scroll', () => arrows(r), {passive: true}));
addEventListener('resize', () => document.querySelectorAll('.row').forEach(arrows));
addEventListener('scroll', () => $('header').classList.toggle('solid', scrollY > 40), {passive: true});
const row = (i, cards) => { const s = $('#rows').children[i]; s.hidden = !cards.length; const r = s.querySelector('.row'); put(r, cards.join('')); arrows(r); };

function render() {
  const q = $('#q').value.trim().toLowerCase(), ok = it => it.title.toLowerCase().includes(q);
  const shows = L.shows.filter(ok), movies = L.movies.filter(ok), all = [...shows, ...movies];
  const recent = L.recent.filter(r => !r.hidden && ok(byId[r.id]));
  row(0, recent.map(r => card({...byId[r.id], seen: r.len && r.pos / r.len}, where(r),
    `<button class="rm" data-rm="${r.id}" title="Remove from Continue Watching" aria-label="Remove ${esc(byId[r.id].title)} from Continue Watching">✕</button>`,
    'data-play="1"')));
  row(1, [...all].sort((a, b) => b.added - a.added).slice(0, 12).map(x => card(x)));
  row(2, shows.map(x => card(x, `${x.eps.length} EP`)));
  row(3, movies.map(x => card(x)));
  $('.empty').hidden = all.length;
  $('#hero').hidden = !all.length;
  if (all.length) {
    hero = byId[recent[0]?.id] ?? all.find(x => x.id === hero?.id) ?? all[Math.floor(Math.random() * all.length)];
    $('#hero').style.backgroundImage = `url(/thumb/${hero.id})`;
    put($('#hero'), `<div><h1>${esc(hero.title)}</h1><button class="btn play" data-id="${hero.id}" data-play="1">▶ ${go(hero)}</button>` +
      (hero.eps ? `<button class="btn more" data-id="${hero.id}">☰ Episodes</button>` : '') + '</div>');
  }
  if ($('#modal').open) byId[cur] ? openShow(byId[cur], season) : $('#modal').close();
}

function openShow(s, n) {
  const seasons = [...new Set(s.eps.map(e => e.s))], r = L.recent.find(r => r.id === s.id);
  cur = s.id;
  season = seasons.includes(n) ? n : r ? byId[r.ep].s : seasons[0];
  put($('#modal'), `<button class="x" aria-label="Close">✕</button>
    <div class="mhero" style="background-image:url(/thumb/${s.id})"><h1>${esc(s.title)}</h1>
    <button class="btn play" data-id="${s.id}" data-play="1">▶ ${go(s)}</button></div>
    ${s.plot ? `<p class="about">${esc(s.plot)}</p>` : ''}
    <div class="tabs">${seasons.map(n => `<button class="tab ${n === season ? 'on' : ''}" data-season="${n}">Season ${n}</button>`).join('')}</div>
    <div class="eps">${s.eps.filter(e => e.s === season).map(e => `<button class="ep ${e.id === r?.ep ? 'last' : ''}" data-id="${e.id}">
      <span>${num(e)}</span><div class="pic"><img loading="lazy" src="/thumb/${e.id}" alt="">${bar(e.seen)}</div>
      <div>${e.id === r?.ep ? `<small>${r.pos ? 'CONTINUE' : 'UP NEXT'}</small>` : ''}<b>${esc(e.name || 'Episode ' + num(e))}</b>
      ${e.plot ? `<p>${esc(e.plot)}</p>` : ''}</div></button>`).join('')}
    ${s.plot ? '<a class="src" href="https://www.tvmaze.com" target="_blank">Episode info: TVmaze</a>' : ''}</div>`);
  if (!$('#modal').open) $('#modal').showModal();
}

async function play(id) {
  const r = await fetch('/play/' + id, {method: 'POST'});
  toast(r.ok ? 'Opening in VLC…' : 'Could not find that file. Rescanning.');
  $('#modal').close(); load();
}

function toast(msg) { const t = $('#toast'); t.textContent = msg; t.style.opacity = 1; setTimeout(() => t.style.opacity = 0, 2000); }

document.addEventListener('click', async e => {
  const m = $('#modal');
  if (e.target === m || e.target.closest('.x')) return m.close();
  const nav = e.target.closest('.nav');
  if (nav) { const r = nav.parentElement.querySelector('.row'); return r.scrollBy({left: (nav.classList.contains('next') ? 1 : -1) * r.clientWidth * 0.8, behavior: 'smooth'}); }
  const rm = e.target.closest('[data-rm]');
  if (rm) { await fetch('/dismiss/' + rm.dataset.rm, {method: 'POST'}); return load(); }
  const tab = e.target.closest('[data-season]');
  if (tab) return openShow(byId[cur], +tab.dataset.season);
  const b = e.target.closest('[data-id]');
  if (!b) return;
  const it = byId[b.dataset.id];
  it?.eps && !b.dataset.play ? openShow(it) : play(b.dataset.id);
});
$('#q').addEventListener('input', render);
document.addEventListener('visibilitychange', () => document.hidden || load());
setInterval(() => document.hidden || load(), 3000);  // new downloads, and your progress after VLC closes
load().then(() => $('#hero .play')?.focus());  // open Flix, press Enter, you're watching
// One Flix window: the newest one stays (it opens in front), older ones close themselves.
const born = performance.timeOrigin + performance.now(), others = new BroadcastChannel('flix');
others.onmessage = e => e.data > born && window.close();
others.postMessage(born);
</script></body></html>'''


def selftest():
    assert clean('www.Example.org    -    Metropolis 1927 1080p BluRay DTS x264-GRP') == 'Metropolis (1927)'
    assert clean('The General 1926 CC 1080p BluRay x265 DDP1 0-GRP') == 'The General (1926)'
    assert clean('Blade.Runner.2049.2017.2160p.UHD') == 'Blade Runner 2049 (2017)'
    assert clean('2001.A.Space.Odyssey.1968.1080p') == '2001 A Space Odyssey (1968)'
    assert clean('Le Voyage dans la Lune') == 'Le Voyage dans la Lune'
    assert clean("Charlotte's Web") == "Charlotte's Web"
    for stem, want in [('The.Show.S01E13.1080p.BluRay.x265-GRP', ('The Show', 1, 13, 13)),
                       ('Mr.Show.S02E01E02.1080p.BluRay', ('Mr Show', 2, 1, 2)),
                       ('Show.S01E01-E03.720p', ('Show', 1, 1, 3)),
                       ('Show.S01E05-1080p', ('Show', 1, 5, 5)),
                       ('Show Name - s3e104 - Title', ('Show Name', 3, 104, 104))]:
        m = EP_RE.search(stem)
        assert (clean(stem[:m.start()]), int(m[1]), int(m[2]), int(m[3] or m[2])) == want, stem
    assert not EP_RE.search('Metropolis 1927 1080p BluRay DTS x264-GRP')

    with tempfile.TemporaryDirectory() as d:
        f = Path(d, 'Film.mkv')
        f.write_bytes(b'x' * 100_000)
        assert settled(f) is None  # written just now: may still be copying
        os.utime(f, (1e9, 1e9))
        assert settled(f) == 1e9
        os.truncate(f, 10_000_000)
        os.utime(f, (1e9, 1e9))
        assert settled(f) is None  # full size, nothing written lately, but pieces missing: a stalled torrent
        assert settled(Path(d, 'gone.mkv')) is None

    show, season2 = {'eps': [{'id': 'a'}, {'id': 'b'}]}, {'eps': [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}]}
    at = lambda pos, ts: {'pos': pos, 'len': 100, 'ts': ts}
    where = lambda t, h: (r := resume(t, h)) and (r['ep'], r['pos'])
    assert where(show, {}) is None  # never started
    assert where(show, {'a': at(40, 1)}) == ('a', 40)
    assert where(show, {'a': at(96, 1)}) == ('b', 0)  # finished: on to the next
    assert where(show, {'a': at(96, 1), 'b': at(96, 2)}) is None  # finished it all...
    assert where(season2, {'a': at(96, 1), 'b': at(96, 2)}) == ('c', 0)  # ...until the next season lands
    assert where(show, {'a': at(1, 3), 'b': at(50, 2)}) == ('a', 1)  # a stray click moves Resume but...
    assert spot({'pos': 50, 'len': 100, 'ts': 2}) == 50  # ...the other episode keeps its place
    assert where({'id': 'm'}, {'m': at(40, 1)}) == ('m', 40) and where({'id': 'm'}, {'m': at(96, 1)}) is None
    print('ok')


if __name__ == '__main__':
    if '--test' in sys.argv:
        sys.exit(selftest())
    url = f'http://127.0.0.1:{PORT}'
    app = next(filter(shutil.which, ('google-chrome-stable', 'google-chrome', 'chromium', 'brave-browser')), None)
    # Its own browser profile, so it's its own process with its own window class ("Flix"): the taskbar shows it as
    # a separate app you can pin, instead of grouping it with your Chrome windows.
    show = lambda: subprocess.Popen([app, f'--app={url}', '--class=Flix', f'--user-data-dir={CACHE / "window"}',
                                     '--no-first-run', '--no-default-browser-check'], start_new_session=True,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if app else webbrowser.open(url)
    try:
        server = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    except OSError:  # port taken: if it's Flix, just open another window
        try:
            if b'<title>Flix</title>' in urllib.request.urlopen(url, timeout=2).read():
                show()
                sys.exit()
        except OSError:
            pass
        sys.exit(f'Port {PORT} is used by another program. Change PORT at the top of {__file__}.')
    CACHE.mkdir(parents=True, exist_ok=True)
    reindex()
    print(f'Flix: {len(MOVIES)} movies, {len(SHOWS)} series → {url}')
    if os.isatty(1):  # hand the terminal back: in the foreground, Ctrl+Z froze Flix while it kept the port
        server.server_close()
        subprocess.Popen([sys.executable, *sys.argv], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print('Running in the background. To stop it: pkill -f bin/flix')
        sys.exit()
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=chores, daemon=True).start()
    show()
    server.serve_forever()
