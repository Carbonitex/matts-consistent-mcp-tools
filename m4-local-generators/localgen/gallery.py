"""Read-only localhost gallery served by the daemon (http://127.0.0.1:8740 by default, loopback only).

  /                              projects in both libraries + active jobs
  /<domain>/<project>            every asset with all its versions (thumbnails / audio players), prompt, spec
  /<domain>/<project>/<id>       one asset: large versions, generation params, analysis, prompt history
  /file/<domain>/<project>/<id>/<v>[?download=1]   the file itself (download=1 -> save-as)
  /thumb/<domain>/<project>/<id>/<v>               cached thumbnail (images)
  POST /generate-image                             one-shot generation API (see Gallery.generate_image)
  POST /write-prompt                               director only: brief -> {"prompt": ...} (same body, no render)

Media is only ever served by looking it up in the store (decrypted in memory), never from a path in the URL. Every
response is Cache-Control: no-store, so the browser keeps no decrypted copy in its disk cache, and requests whose Host
header isn't this loopback address are refused (DNS-rebinding protection).
"""

from __future__ import annotations

import html
import json
import select
import socket
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from .webui import PUBLIC_USAGE, page

CSS = """
*{box-sizing:border-box} body{font:14px/1.45 -apple-system,system-ui,sans-serif;background:#10141c;color:#e8e4da;
margin:0;padding:18px 22px 60px} a{color:#8fc1ff;text-decoration:none} a:hover{text-decoration:underline}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:0} .muted{color:#8a94a6;font-size:12px}
.crumbs{margin-bottom:14px;color:#8a94a6} .bar{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin:8px 0 16px}
input[type=search]{background:#0b0f16;color:#e8e4da;border:1px solid #2a3344;border-radius:6px;padding:5px 9px;width:260px}
.asset{border:1px solid #232c3b;border-radius:10px;background:#151b26;padding:12px 14px;margin:12px 0}
.vers{display:flex;flex-wrap:wrap;gap:10px;margin-top:8px}
.v{border:1px solid #2a3344;border-radius:8px;padding:6px;background:#0f141d;width:212px}
.v.sel{border-color:#5ee27a;box-shadow:0 0 0 1px #5ee27a}
.v img{width:200px;height:200px;object-fit:contain;display:block;border-radius:4px;cursor:zoom-in;
background:repeating-conic-gradient(#3a3f48 0 25%,#2a2e36 0 50%) 50%/16px 16px}
.v .row{display:flex;justify-content:space-between;font-size:12px;margin-top:4px;gap:6px}
.v audio{width:200px;height:30px} .rej{color:#ff8f7a;font-size:11px} .tr{color:#9fd3ff;font-size:11px}
.prompt{white-space:pre-wrap;font-size:12.5px;color:#cfd6df;margin-top:6px;max-height:7.5em;overflow:auto}
.big .v{width:auto;max-width:100%} .big .v img{width:auto;height:auto;max-width:min(100%,900px);max-height:80vh}
pre{white-space:pre-wrap;background:#0b0f16;border:1px solid #232c3b;border-radius:6px;padding:8px;font-size:12px}
.jobs{background:#1b2232;border:1px solid #2f3a52;border-radius:8px;padding:8px 12px;margin-bottom:14px;font-size:13px}
.tag{display:inline-block;background:#263049;border-radius:10px;padding:0 7px;font-size:11px;margin-right:4px}
#zoom{position:fixed;inset:0;background:rgba(0,0,0,.88);display:none;align-items:center;justify-content:center;z-index:9}
#zoom img{max-width:96vw;max-height:94vh;background:repeating-conic-gradient(#3a3f48 0 25%,#2a2e36 0 50%) 50%/20px 20px}
"""

JS = """
function zoom(src){const z=document.getElementById('zoom');z.querySelector('img').src=src;z.style.display='flex'}
function filt(q){q=q.toLowerCase();document.querySelectorAll('.asset').forEach(a=>{
 a.style.display=a.dataset.k.includes(q)?'':'none'})}
"""


def client_gone(h) -> bool:
    """True once the HTTP client has closed its connection (the request body is already fully read, so a readable
    socket that yields no data means EOF)."""
    try:
        ready, _, _ = select.select([h.connection], [], [], 0)
        return bool(ready) and h.connection.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


class Gallery:
    def __init__(self, daemon, port: int):
        self.d = daemon
        self.port = port
        self.stores = {"image": daemon.image.store, "sound": daemon.sound.store}
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def start(self) -> None:
        gal = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.headers.get("Host", "") not in gal.hosts:
                    return gal.send(self, 421, "wrong host", "text/plain")
                path = urlparse(self.path).path
                if path not in ("/generate-image", "/write-prompt"):
                    return gal.send(self, 404, "not found", "text/plain")
                try:
                    gal.generate_image(self, prompt_only=path == "/write-prompt")
                except Exception as e:  # noqa: BLE001
                    gal.send(self, 500, f"{type(e).__name__}: {e}", "text/plain")

            def do_GET(self):
                if self.headers.get("Host", "") not in gal.hosts:
                    return gal.send(self, 421, "<pre>wrong host</pre>")
                try:
                    gal.route(self)
                except Exception as e:  # noqa: BLE001
                    gal.send(self, 500, f"<pre>{esc(type(e).__name__)}: {esc(e)}</pre>")

        srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, name="gallery", daemon=True).start()

    # ------------------------------------------------------------ plumbing

    def send(self, h, code: int, body: str | bytes, ctype: str = "text/html; charset=utf-8", extra: dict | None = None):
        data = body.encode() if isinstance(body, str) else body
        h.send_response(code)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def page(self, title: str, crumbs: str, body: str, refresh: int | None = None) -> str:
        meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        return (f"<!doctype html><html><head><meta charset=utf-8><title>{esc(title)}</title>{meta}<style>{CSS}</style>"
                f"<script>{JS}</script></head><body><div class=crumbs>{crumbs}</div>{self.jobs_html()}{body}"
                f"<div id=zoom onclick=\"this.style.display='none'\"><img></div></body></html>")

    def jobs_html(self) -> str:
        jobs = self.d.jobs.list(active_only=True)
        if not jobs:
            return ""
        rows = []
        for j in jobs:
            p = j.get("progress") or {}
            bits = [j["kind"], j["status"], str(p.get("current", "")), p.get("stage", "")]
            if p.get("total") and "step" in p:
                bits.append(f"{p['step']}/{p['total']}")
            rows.append(f"<div>⏳ <b>{esc(j['job_id'])}</b> · " + " · ".join(esc(b) for b in bits if b) + "</div>")
        return f"<div class=jobs>{''.join(rows)}<div class=muted>active jobs (page auto-refreshes with ?refresh=10)</div></div>"

    def route(self, h) -> None:
        u = urlparse(h.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        refresh = int(q["refresh"]) if q.get("refresh", "").isdigit() else None
        if not parts:
            return self.send(h, 200, self.home(refresh))
        if parts == ["generate"]:
            return self.send(h, 200, page())
        if parts[0] in ("file", "thumb") and len(parts) == 5 and parts[1] in self.stores and parts[4].isdigit():
            return self.file(h, parts[0], parts[1], parts[2], parts[3], int(parts[4]), bool(q.get("download")))
        if parts[0] in self.stores and len(parts) == 2:
            return self.send(h, 200, self.project_page(parts[0], parts[1], refresh))
        if parts[0] in self.stores and len(parts) == 3:
            return self.send(h, 200, self.asset_page(parts[0], parts[1], parts[2], refresh))
        self.send(h, 404, "<pre>not found</pre>")

    # ------------------------------------------------------------ pages

    def home(self, refresh) -> str:
        body = ["<h1>localgen gallery</h1><div class=muted>Images and sounds in the local libraries. "
                "Links open full-size; ⬇ downloads. <a href='/generate'>✨ generator page</a></div>"]
        for dom, store in self.stores.items():
            projs = store.projects()
            body.append(f"<div class=asset><h2>{'🖼' if dom == 'image' else '🔊'} {dom}s</h2>")
            if not projs:
                body.append("<div class=muted>empty</div>")
            for p in projs:
                body.append(f"<div><a href='/{dom}/{quote(p['project'])}'>{esc(p['project'])}</a> "
                            f"<span class=muted>{p['assets']} asset(s)</span></div>")
            body.append("</div>")
        return self.page("localgen gallery", "<a href='/'>gallery</a>", "".join(body), refresh)

    def version_card(self, dom: str, a: dict, v: dict, big: bool = False) -> str:
        base = f"{quote(dom)}/{quote(a['project'])}/{quote(a['id'])}/{v['version']}"
        sel = " sel" if a.get("selected_version") == v["version"] else ""
        m = v.get("metrics") or {}
        info = []
        if dom == "image":
            src = f"/file/{base}" if big else f"/thumb/{base}"
            media = f"<img loading=lazy src='{src}' onclick=\"zoom('/file/{base}')\" title='{esc(v['ref'])}'>"
            if m.get("size"):
                info.append(f"{m['size'][0]}×{m['size'][1]}")
            if v["params"].get("model"):
                info.append(v["params"]["model"])
            if m.get("seconds"):
                info.append(f"{m['seconds']}s")
        else:
            media = f"<audio controls preload=none src='/file/{base}'></audio>"
            if m.get("seconds") is not None:
                info.append(f"{m['seconds']}s")
            if m.get("lufs") is not None:
                info.append(f"{m['lufs']} LUFS")
        extra = ""
        if m.get("reject"):
            extra += f"<div class=rej>{esc(', '.join(m['reject']))}</div>"
        if m.get("transcript"):
            extra += f"<div class=tr>“{esc(m['transcript'])}” {('WER ' + str(m['wer'])) if 'wer' in m else ''}</div>"
        if big and v.get("analysis"):
            extra += f"<div class=prompt><b>analysis:</b> {esc(v['analysis'])}</div>"
        if big and v.get("params"):
            extra += f"<pre>{esc(json.dumps(v['params'], indent=1))}</pre>"
        return (f"<div class='v{sel}'>{media}<div class=row><b>v{v['version']}{' ✓' if sel else ''}</b>"
                f"<span class=muted>{esc(' · '.join(info))}</span>"
                f"<a href='/file/{base}?download=1' title='download'>⬇</a></div>{extra}</div>")

    def project_page(self, dom: str, project: str, refresh) -> str:
        store = self.stores[dom]
        assets = store.list(project, limit=5000)
        body = [f"<h1>{esc(project)} <span class=muted>{dom}s · {len(assets)} asset(s)</span></h1>"
                f"<div class=bar><input type=search placeholder='filter ids, prompts, tags…' oninput='filt(this.value)'>"
                f"<a href='?refresh=10'>auto-refresh</a><a href='?'>stop refresh</a></div>"]
        for a in assets:
            vs = store.versions(project, a["id"])
            key = " ".join([a["id"], a["prompt"] or "", a["brief"] or "", " ".join(a["tags"])]).lower()
            spec = " ".join(f"{k}={v}" for k, v in a["spec"].items() if k != "references")
            tags = "".join(f"<span class=tag>{esc(t)}</span>" for t in a["tags"])
            cards = "".join(self.version_card(dom, a, v) for v in reversed(vs)) or "<div class=muted>no versions</div>"
            body.append(
                f"<div class=asset data-k='{esc(key)}'><h2><a href='/{dom}/{quote(project)}/{quote(a['id'])}'>"
                f"{esc(a['id'])}</a> {tags}</h2><div class=muted>{esc(spec)}</div>"
                + (f"<div class=prompt>{esc(a['prompt'])}</div>" if a["prompt"] else
                   f"<div class=prompt>{esc(a['brief'] or '')}</div>")
                + f"<div class=vers>{cards}</div></div>")
        crumbs = f"<a href='/'>gallery</a> / {dom}s / {esc(project)}"
        return self.page(f"{project} · {dom}s", crumbs, "".join(body), refresh)

    def asset_page(self, dom: str, project: str, asset_id: str, refresh) -> str:
        store = self.stores[dom]
        a = store.get(project, asset_id)
        if not a:
            return self.page("not found", "<a href='/'>gallery</a>", "<h1>not found</h1>")
        vs = store.versions(project, asset_id)
        hist = store.prompt_history(project, asset_id, 20)
        body = [f"<h1>{esc(project)}:{esc(asset_id)}</h1>",
                f"<div class=muted>selected: {a['selected_version'] or '—'} · spec: {esc(json.dumps(a['spec']))}</div>"]
        if a["brief"]:
            body.append(f"<div class=prompt><b>brief:</b> {esc(a['brief'])}</div>")
        if a["prompt"]:
            body.append(f"<div class=prompt><b>prompt:</b> {esc(a['prompt'])}</div>")
        body.append("<div class='vers big'>" + "".join(self.version_card(dom, a, v, big=True) for v in reversed(vs))
                    + "</div>")
        if hist:
            body.append("<h2 style='margin-top:18px'>prompt history</h2>")
            for p in hist:
                body.append(f"<div class=prompt><span class=muted>{time.strftime('%Y-%m-%d %H:%M', time.localtime(p['ts']))}"
                            f" · {esc(p['author'])}</span><br>{esc(p['prompt'])}</div>")
        crumbs = (f"<a href='/'>gallery</a> / {dom}s / <a href='/{dom}/{quote(project)}'>{esc(project)}</a> / "
                  f"{esc(asset_id)}")
        return self.page(f"{asset_id}", crumbs, "".join(body), refresh)

    # ------------------------------------------------------------ one-shot API

    def generate_image(self, h, public: bool = False, prompt_only: bool = False) -> None:
        """POST /generate-image with a JSON body -> the image bytes (200), or a plain-text error.

        {"prompt": "..."} uses the prompt as-is; {"brief": "..."} has the director write it first. Optional: model
        (base|turbo, default base), width, height, alpha, tileable, seed, steps, max_megapixels,
        instructions, images ([base64] reference images), references (library refs, need project), project (read-only:
        style guide + refs), format (png|webp|jpg), quality, raw (untouched model output), timeout (seconds, max 1800).
        Nothing is stored. Answers 504 and cancels the render after the timeout.

        prompt_only (POST /write-prompt): same body with a brief; only the director runs, and the answer is JSON
        {"prompt": "..."}, the exact text /generate-image would have rendered.

        Requires Content-Type: application/json and no foreign Origin, so a web page can't trigger renders (that
        content type forces a CORS preflight, which this server never approves)."""
        from .store import StoreError

        if h.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.send(h, 415, "Content-Type must be application/json", "text/plain")
        origin = h.headers.get("Origin")
        same = f"http://{h.headers.get('Host', '')}"  # the generator page posting to its own server
        if origin and origin != same and (public or origin not in {f"http://{x}" for x in self.hosts}):
            return self.send(h, 403, "cross-origin requests are not allowed", "text/plain")
        n = int(h.headers.get("Content-Length") or 0)
        if n <= 0 or n > 100_000_000:
            return self.send(h, 400, "missing or oversized body", "text/plain")
        try:
            params = json.loads(h.rfile.read(n))
            if not isinstance(params, dict):
                raise ValueError("body must be a JSON object")
            job = self.d.image.oneshot(params, prompt_only=prompt_only)
        except (StoreError, ValueError, KeyError) as e:
            return self.send(h, 400, str(e), "text/plain")
        timeout = max(1.0, min(1800.0, float(params.get("timeout") or 1800)))
        deadline = time.time() + timeout
        while not job.done_event.wait(1.0):
            if client_gone(h):  # caller hung up (Stop in the page, Ctrl-C ...): free the GPU within one step
                job.cancel()
                return
            if time.time() > deadline:
                job.cancel()
                return self.send(h, 504, f"timed out after {timeout:.0f}s (render cancelled)", "text/plain")
        if job.status != "done":
            return self.send(h, 500, job.error or job.status, "text/plain")
        r = job.result
        if prompt_only:
            return self.send(h, 200, json.dumps({"prompt": r["prompt"]}), "application/json")
        ctype = {"png": "image/png", "webp": "image/webp"}.get(r["format"], "image/jpeg")
        self.send(h, 200, r["data"], ctype, {"X-Seed": str(r["seed"]), "X-Model": r["model"],
                                             "X-Prompt": quote(r["prompt"], safe="")})

    def start_public(self, host: str, port: int, max_inflight: int) -> None:
        """The public listener (public_api_host: loopback by default, 0.0.0.0 for every IPv4 interface): nothing but POST /generate-image, POST /write-prompt (director
        only), the generator page and GET /health. No gallery, no
        library reads beyond what generate_image does, no other routes."""
        gal = self
        slots = threading.BoundedSemaphore(max(1, max_inflight))

        class P(BaseHTTPRequestHandler):
            server_version = "localgen"
            sys_version = ""

            def log_message(self, *a):
                pass

            def do_GET(self):
                path = urlparse(self.path).path
                if path == "/health":
                    return gal.send(self, 200, "ok", "text/plain")
                if path == "/":
                    return gal.send(self, 200, page())
                if path == "/generate-image":
                    return gal.send(self, 405, PUBLIC_USAGE, "text/plain; charset=utf-8", {"Allow": "POST"})
                gal.send(self, 404, "not found (this port only serves POST /generate-image and GET /health)",
                         "text/plain")

            def do_POST(self):
                path = urlparse(self.path).path
                if path not in ("/generate-image", "/write-prompt"):
                    return gal.send(self, 404, "not found", "text/plain")
                if not slots.acquire(blocking=False):
                    return gal.send(self, 503, "busy: too many requests in flight, retry later", "text/plain",
                                    {"Retry-After": "60"})
                try:
                    gal.generate_image(self, public=True, prompt_only=path == "/write-prompt")
                except Exception as e:  # noqa: BLE001
                    gal.send(self, 500, f"{type(e).__name__}", "text/plain")
                finally:
                    slots.release()

        srv = ThreadingHTTPServer((host, port), P)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, name="public-api", daemon=True).start()

    # ------------------------------------------------------------ files

    def file(self, h, kind: str, dom: str, project: str, asset_id: str, version: int, download: bool) -> None:
        store = self.stores[dom]
        from .image.service import thumb_bytes

        v = store.version(project, asset_id, version)
        if not v:
            return self.send(h, 404, "<pre>not found</pre>")
        if kind == "thumb" and dom == "image":
            return self.send(h, 200, store.thumbnail(v, lambda d: thumb_bytes(d, 400, png=True)[0]), "image/png")
        ctype = mimetypes.guess_type(f"x{v['ext']}")[0] or "application/octet-stream"
        extra = {}
        if download:
            name = quote(f"{project}_{asset_id}_v{version}{v['ext']}")
            extra["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
        self.send(h, 200, store.data(v), ctype, extra)
