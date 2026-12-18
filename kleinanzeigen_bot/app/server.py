#!/usr/bin/env python3
"""Kleinanzeigen Bot add-on: creates new kleinanzeigen.de ads on request of the Claude skill.

Two servers:

* API on port 8099 (Bearer token, reachable through a Cloudflare tunnel or the LAN):
    GET  /health
    GET  /search?q=...&min=&max=   price research on kleinanzeigen.de
    POST /ads                      queue an ad: {"ad": {...}, "images": [{"name", "data"}], "mode"}
    GET  /jobs                     last jobs
    GET  /jobs/<id>                one job incl. log tail
    POST /jobs/<id>/continue       press ENTER for the bot after a captcha was solved
    POST /jobs/<id>/cancel

* Ingress on port 8098 (only the Home Assistant ingress proxy may connect): sidebar panel with
  the bot's browser desktop and a "Weiter" button for captchas.

The ingress panel, the captcha handling and the bot settings follow the Kleinanzeigen Bridge
add-on by Sebastian Kornehl (https://github.com/skornehl/ha-addons, MIT license).
"""

import asyncio
import base64
import codecs
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

DATA = Path(os.environ.get("DATA_DIR", "/data"))
BOT = os.environ.get("BOT_BINARY", "/opt/kleinanzeigen-bot")
JOBS_DIR = DATA / "jobs"
PROFILE_DIR = DATA / "browser-profile"
API_PORT = 8099
INGRESS_PORT = 8098
INGRESS_PEERS = {"172.30.32.2", "127.0.0.1"}  # HA ingress proxy (and local tests)
VNC_URL = "http://127.0.0.1:6080"
JOB_TIMEOUT_S = 30 * 60  # generous, the bot may wait for a captcha
MAX_IMAGES = 20
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
PROMPT_RE = re.compile(r"Press a key|Press ENTER|press Enter", re.IGNORECASE)
# Roughly halves Chromium's memory (measured ~620 MB -> ~330 MB with one ad page open),
# so the add-on also fits next to Home Assistant on a Raspberry Pi with 2 GB RAM.
LOW_MEMORY_ARGS = [
    "--renderer-process-limit=1",
    "--disable-site-isolation-trials",
    "--in-process-gpu",
    "--disable-features=site-per-process,Translate,OptimizationHints,MediaRouter,BackForwardCache,"
    "AudioServiceOutOfProcess",
    "--disable-background-networking",
    "--disable-component-update",
    "--js-flags=--max-old-space-size=192",
    "--disk-cache-size=33554432",
]
MANAGED_FIELDS = ("id", "created_on", "updated_on", "content_hash", "images_hash", "repost_count",
                  "price_reduction_count", "online_state", "expires_on", "contact")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("kleinanzeigen")


def load_options():
    return json.loads((DATA / "options.json").read_text(encoding="utf-8"))


def mem_available_mb():
    """MemAvailable of the host (containers see the host's /proc/meminfo)."""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def slugify(text):
    text = text.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:40] or "anzeige"


# =============================================================================== jobs


class Jobs:
    def __init__(self, options):
        self.options = options
        self.jobs = {}
        self.queue = asyncio.Queue()
        self.process = None
        self.current = None

    # ---------------------------------------------------------------- storage
    def load(self):
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        for path in sorted(JOBS_DIR.glob("*/job.json")):
            job = json.loads(path.read_text(encoding="utf-8"))
            if job["status"] in ("queued", "running", "waiting_for_user"):
                job.update(status="failed", message="Add-on wurde während des Jobs neu gestartet.")
                self.save(job)
            self.jobs[job["id"]] = job

    def save(self, job):
        (JOBS_DIR / job["id"] / "job.json").write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    def recent(self, n=20):
        jobs = sorted(self.jobs.values(), key=lambda j: j["created"], reverse=True)[:n]
        return [{k: v for k, v in j.items() if k != "log"} for j in jobs]

    # ---------------------------------------------------------------- creation
    def bot_config(self):
        contact = {"name": self.options.get("contact_name", ""), "zipcode": self.options.get("zipcode", "")}
        if self.options.get("phone"):
            contact["phone"] = str(self.options["phone"])
        return {
            "ad_files": ["./ad_*.json"],
            "ad_defaults": {
                "active": True,
                "type": "OFFER",
                "price_type": "NEGOTIABLE",
                "shipping_type": "PICKUP",
                "contact": contact,
                "description_suffix": self.options.get("description_suffix") or "",
            },
            "login": {  # credentials come from the environment, never from a file
                "username": "${KLEINANZEIGEN_BOT_USERNAME}",
                "password": "${KLEINANZEIGEN_BOT_PASSWORD}",
            },
            "browser": {
                "arguments": ["--no-sandbox", "--disable-dev-shm-usage", *LOW_MEMORY_ARGS],
                # keep cookies between runs, so the bot does not log in (and risk a captcha) every time
                "use_private_window": False,
                "user_data_dir": str(PROFILE_DIR),
            },
            "captcha": {"auto_restart": False},
            "update_check": {"enabled": False},
        }

    @staticmethod
    def validate(ad, images, mode):
        errors = []
        if mode not in ("publish", "draft", "verify"):
            errors.append("mode muss publish, draft oder verify sein")
        title = str(ad.get("title", "")).strip()
        if not title:
            errors.append("title fehlt")
        elif len(title) > 65:
            errors.append(f"title hat {len(title)} Zeichen, Kleinanzeigen erlaubt 65")
        if len(str(ad.get("description", "")).strip()) < 10:
            errors.append("description fehlt oder ist zu kurz")
        if not ad.get("category"):
            errors.append("category fehlt")
        if ad.get("price_type", "NEGOTIABLE") != "GIVE_AWAY" and ad.get("price") in (None, ""):
            errors.append("price fehlt")
        if ad.get("shipping_type") == "SHIPPING" and not ad.get("shipping_options"):
            errors.append("shipping_type SHIPPING braucht shipping_options, z. B. [\"DHL_2\"]")
        if len(images) > MAX_IMAGES:
            errors.append(f"höchstens {MAX_IMAGES} Bilder")
        if mode != "verify" and not images:
            errors.append("mindestens ein Bild nötig")
        return errors

    def create(self, body):
        ad = dict(body.get("ad") or {})
        images = list(body.get("images") or [])
        mode = body.get("mode", "publish")
        errors = self.validate(ad, images, mode)
        if errors:
            return None, errors

        job_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        job_dir = JOBS_DIR / job_id
        job_dir.mkdir(parents=True)
        names = []
        for i, img in enumerate(images, 1):
            ext = Path(str(img.get("name", ""))).suffix.lower()
            name = f"bild_{i:02d}{ext if ext in ('.jpg', '.jpeg', '.png') else '.jpg'}"
            (job_dir / name).write_bytes(base64.b64decode(img["data"], validate=True))
            names.append(name)
        for key in MANAGED_FIELDS:
            ad.pop(key, None)
        ad.update(active=True, images=names)
        (job_dir / f"ad_{slugify(ad['title'])}.json").write_text(
            json.dumps(ad, ensure_ascii=False, indent=2), encoding="utf-8")
        (job_dir / "config.json").write_text(
            json.dumps(self.bot_config(), ensure_ascii=False, indent=2), encoding="utf-8")

        job = {"id": job_id, "mode": mode, "title": ad["title"], "status": "queued",
               "message": "wartet auf den Bot", "created": time.time(), "log": []}
        self.jobs[job_id] = job
        self.save(job)
        self.queue.put_nowait(job_id)
        return job, None

    # ---------------------------------------------------------------- running
    async def worker(self):
        while True:
            job_id = await self.queue.get()
            job = self.jobs[job_id]
            self.current = job
            try:
                await self.run(job)
            except Exception as err:  # keep the worker alive whatever happens
                LOG.exception("job %s", job_id)
                job.update(status="failed", message=f"interner Fehler: {err}")
            finally:
                job["finished"] = time.time()
                self.save(job)
                self.current = None
                LOG.info("job %s: %s", job_id, job["status"])

    def _log(self, job, line, logfile):
        line = ANSI_RE.sub("", line).rstrip()
        if line:
            logfile.write(line + "\n")
            logfile.flush()
            job["log"].append(line)
            del job["log"][:-60]

    async def run(self, job):
        job_dir = JOBS_DIR / job["id"]
        command = {"publish": ["publish", "--ads=new"], "draft": ["draft", "--ads=new"],
                   "verify": ["verify"]}[job["mode"]]
        env = {**os.environ, "DISPLAY": ":99",
               "KLEINANZEIGEN_BOT_USERNAME": self.options.get("kleinanzeigen_email", ""),
               "KLEINANZEIGEN_BOT_PASSWORD": self.options.get("kleinanzeigen_password", "")}
        # Starting Chromium with too little free memory pushes the host into swap and can freeze
        # Home Assistant. Refuse instead.
        min_free = int(self.options.get("min_free_memory_mb") or 0)
        available = mem_available_mb()
        if min_free and available is not None and available < min_free:
            job.update(status="failed", exit_code=None,
                       message=f"Zu wenig freier Arbeitsspeicher auf dem Home-Assistant-Rechner "
                               f"({available} MB frei, mindestens {min_free} MB nötig). "
                               "Andere Add-ons stoppen oder später erneut versuchen.")
            LOG.warning("job %s: abgelehnt, nur %s MB frei", job["id"], available)
            return
        job.update(status="running", message="Bot läuft", started=time.time())
        self.save(job)
        LOG.info("job %s: %s '%s'", job["id"], " ".join(command), job["title"])

        self.process = await asyncio.create_subprocess_exec(
            BOT, "--workspace-mode=portable", "--config", str(job_dir / "config.json"), "--lang=en", *command,
            cwd=job_dir, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ""
        rc = None
        with open(job_dir / "bot.log", "w", encoding="utf-8") as logfile:
            try:
                async with asyncio.timeout(JOB_TIMEOUT_S):
                    while chunk := await self.process.stdout.read(4096):
                        buf += decoder.decode(chunk)
                        *lines, buf = buf.split("\n")
                        for line in lines:
                            self._log(job, line, logfile)
                        # input() prompts end without a newline, so check the rest as well
                        if any(PROMPT_RE.search(ANSI_RE.sub("", t)) for t in (*lines, buf)):
                            job.update(status="waiting_for_user",
                                       message="Der Bot wartet auf dich: Captcha oder Bestätigung im "
                                               "Kleinanzeigen-Panel von Home Assistant lösen, dann „Weiter“.")
                            self._log(job, buf, logfile)
                            buf = ""
                            self.save(job)
                    rc = await self.process.wait()
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
            finally:
                self._log(job, buf + decoder.decode(b"", final=True), logfile)
                self.process = None

        ad_id = None
        for path in job_dir.glob("ad_*.json"):
            ad_id = json.loads(path.read_text(encoding="utf-8")).get("id")
        if rc is None:
            job.update(status="failed", message=f"Abgebrochen nach {JOB_TIMEOUT_S // 60} min.")
        elif rc != 0:
            job.update(status="failed", message="Der Bot hat einen Fehler gemeldet, siehe log.")
        elif job["mode"] == "publish" and not ad_id:
            job.update(status="failed", message="Bot ist durchgelaufen, hat aber keine Anzeigen-ID gespeichert.")
        else:
            job.update(status="done", message={"publish": "Anzeige ist online.",
                                               "draft": "Entwurf ist gespeichert.",
                                               "verify": "Anzeige ist gültig, nichts hochgeladen."}[job["mode"]])
        if ad_id:
            job.update(ad_id=str(ad_id), url=f"https://www.kleinanzeigen.de/s-anzeige/{ad_id}")
        job["exit_code"] = rc

    async def send_continue(self, job_id=None):
        job, proc = self.current, self.process
        if not job or not proc or proc.stdin is None or job["status"] != "waiting_for_user":
            return False
        if job_id and job["id"] != job_id:
            return False
        proc.stdin.write(b"\n")
        await proc.stdin.drain()
        job.update(status="running", message="Fortgesetzt")
        return True

    async def cancel(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            return False
        if job["status"] == "queued":
            job.update(status="failed", message="Abgebrochen")
            self.save(job)
            return True
        if self.current is job and self.process:
            self.process.kill()
            return True
        return False


# =============================================================================== price research

PRICE_RE = re.compile(r"^(?:(\d[\d.]*)\s*€\s*(VB)?|VB|Zu verschenken)$")
ZIP_RE = re.compile(r"^\d{5}\s")
DATE_RE = re.compile(r"^(\d\d\.\d\d\.\d{4}|Heute.*|Gestern.*)$")


def search_url(q, min_price=None, max_price=None):
    path = "/s-"
    if min_price or max_price:
        path += f"preis:{min_price or ''}:{max_price or ''}/"
    return "https://www.kleinanzeigen.de" + path + urllib.parse.quote(slugify(q)) + "/k0"


def parse_results(page):
    results = []
    for chunk in re.split(r"(?=<article )", page)[1:]:
        chunk = chunk.split("</article>")[0]
        m = re.search(r'data-adid="(\d+)"[^>]*data-href="([^"]+)"', chunk)
        if not m:
            continue
        item = {"id": m.group(1), "url": "https://www.kleinanzeigen.de" + m.group(2)}
        ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', chunk, re.S)
        if ld:
            try:
                item["title"] = json.loads(ld.group(1)).get("title")
            except ValueError:
                pass
        body = re.sub(r"<(script|svg)\b.*?</\1>", "", chunk, flags=re.S)
        texts = [t.strip() for t in html.unescape(re.sub(r"<[^>]+>", "|", body)).split("|") if t.strip()]
        prices = []
        for t in texts:
            if PRICE_RE.match(t):
                prices.append(t)
            elif ZIP_RE.match(t) and "location" not in item:
                item["location"] = t
            elif DATE_RE.match(t) and "date" not in item:
                item["date"] = t
        if prices:
            first = PRICE_RE.match(prices[0])
            item.update(price_text=prices[0], vb="VB" in prices[0],
                        price=int(first.group(1).replace(".", "")) if first.group(1) else None)
            if len(prices) > 1 and PRICE_RE.match(prices[1]).group(1):
                item["old_price"] = int(PRICE_RE.match(prices[1]).group(1).replace(".", ""))
        item["shipping"] = "Versand möglich" in texts
        item["direct_buy"] = "Direkt kaufen" in texts
        results.append(item)
    return results


async def search(q, min_price=None, max_price=None):
    url = search_url(q, min_price, max_price)
    async with ClientSession(timeout=ClientTimeout(total=30)) as session:
        async with session.get(url, headers={"User-Agent": UA, "Accept-Language": "de-DE,de;q=0.9"}) as resp:
            resp.raise_for_status()
            page = await resp.text()
    items = parse_results(page)
    prices = sorted(i["price"] for i in items if i.get("price"))
    stats = {}
    if prices:
        n = len(prices)
        stats = {"count": n, "min": prices[0], "p25": prices[n // 4], "median": prices[n // 2],
                 "p75": prices[(3 * n) // 4], "max": prices[-1],
                 "vb_share": round(sum(1 for i in items if i.get("vb")) / len(items), 2),
                 "shipping_share": round(sum(1 for i in items if i["shipping"]) / len(items), 2)}
    return {"query": q, "url": url, "stats": stats, "results": items}


# =============================================================================== API app


def build_api(jobs, token):
    @web.middleware
    async def auth(request, handler):
        if request.path != "/health":
            given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if not hmac.compare_digest(given.encode(), token.encode()):
                return web.json_response({"error": "falscher oder fehlender API-Token"}, status=401)
        return await handler(request)

    app = web.Application(middlewares=[auth], client_max_size=80 * 1024 ** 2)
    routes = web.RouteTableDef()

    def dump(obj, status=200):
        return web.json_response(obj, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False, indent=2))

    @routes.get("/health")
    async def health(_):
        return dump({"ok": True, "queue": jobs.queue.qsize(), "mem_available_mb": mem_available_mb()})

    @routes.get("/search")
    async def do_search(request):
        q = request.query.get("q", "").strip()
        if not q:
            return dump({"error": "Parameter q fehlt"}, 400)
        try:
            return dump(await search(q, request.query.get("min"), request.query.get("max")))
        except Exception as err:
            return dump({"error": f"Suche fehlgeschlagen: {err}"}, 502)

    @routes.post("/ads")
    async def create(request):
        try:
            body = await request.json()
            job, errors = jobs.create(body)
        except (ValueError, KeyError, TypeError) as err:
            return dump({"error": f"ungültige Daten: {err}"}, 400)
        if errors:
            return dump({"error": "Anzeige unvollständig", "details": errors}, 400)
        return dump({k: v for k, v in job.items() if k != "log"}, 202)

    @routes.get("/jobs")
    async def list_jobs(_):
        return dump(jobs.recent())

    @routes.get("/jobs/{id}")
    async def get_job(request):
        job = jobs.jobs.get(request.match_info["id"])
        return dump(job) if job else dump({"error": "nicht gefunden"}, 404)

    @routes.post("/jobs/{id}/continue")
    async def cont(request):
        return dump({"sent": await jobs.send_continue(request.match_info["id"])})

    @routes.post("/jobs/{id}/cancel")
    async def cancel(request):
        return dump({"cancelled": await jobs.cancel(request.match_info["id"])})

    app.add_routes(routes)
    return app


# =============================================================================== ingress app


def build_ingress(jobs):
    @web.middleware
    async def peer_filter(request, handler):
        if (request.remote or "") not in INGRESS_PEERS:
            LOG.warning("Ingress abgewiesen: %s %s von %s", request.method, request.path, request.remote)
            raise web.HTTPForbidden()
        return await handler(request)

    app = web.Application(middlewares=[peer_filter])
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        prefix = request.headers.get("X-Ingress-Path", "").strip("/")
        ws_path = f"{prefix}/vnc/websockify" if prefix else "vnc/websockify"
        job = jobs.current or (jobs.recent(1) or [{}])[0]
        waiting = job.get("status") == "waiting_for_user"
        button = ('<form method="post" action="continue"><button>Weiter (Captcha gelöst)</button></form>'
                  if waiting else "")
        page = INDEX_HTML.format(
            title=html.escape(str(job.get("title", "–"))), status=html.escape(str(job.get("status", "bereit"))),
            message=html.escape(str(job.get("message", ""))), button=button, ws_path=ws_path)
        return web.Response(text=page, content_type="text/html")

    @routes.post("/continue")
    async def cont(_):
        await jobs.send_continue()
        raise web.HTTPSeeOther("./")

    @routes.route("*", "/vnc/{tail:.*}")
    async def vnc_proxy(request):
        tail = request.match_info["tail"]
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await ws_proxy(request, f"ws://127.0.0.1:6080/{tail}")
        async with ClientSession() as session:
            async with session.request(request.method, f"{VNC_URL}/{tail}", params=request.query,
                                       data=await request.read()) as resp:
                body = await resp.read()
                headers = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "cache-control")}
                return web.Response(body=body, status=resp.status, headers=headers)

    app.add_routes(routes)
    return app


async def ws_proxy(request, target):
    protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
    client = web.WebSocketResponse(protocols=protocols, max_msg_size=0)
    await client.prepare(request)
    async with ClientSession() as session:
        # KasmVNC rejects websockets without an Origin header
        async with session.ws_connect(target, protocols=protocols, max_msg_size=0,
                                      headers={"Origin": VNC_URL}) as server:
            async def pump(src, dst):
                async for msg in src:
                    if msg.type == WSMsgType.BINARY:
                        await dst.send_bytes(msg.data)
                    elif msg.type == WSMsgType.TEXT:
                        await dst.send_str(msg.data)
                    else:
                        break

            tasks = [asyncio.create_task(pump(client, server)), asyncio.create_task(pump(server, client))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
    return client


INDEX_HTML = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kleinanzeigen</title>
<style>
 body {{ margin: 0; font-family: system-ui, sans-serif; background: #111; color: #eee; }}
 header {{ padding: 8px 16px; font-size: 14px; display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }}
 button {{ font-size: 15px; padding: 6px 14px; border-radius: 6px; border: 0; background: #4caf50; color: #fff; }}
 iframe {{ border: 0; width: 100%; height: calc(100vh - 56px); background: #000; }}
</style></head>
<body>
<header><span>Letzte Anzeige: <b>{title}</b> · Status: <b>{status}</b> · {message}</span>{button}</header>
<iframe src="vnc/index.html?autoconnect=1&resize=remote&path={ws_path}"></iframe>
</body></html>
"""


# =============================================================================== main


async def main():
    options = load_options()
    token = (options.get("api_token") or "").strip()
    if len(token) < 24:
        raise SystemExit("api_token fehlt oder ist kürzer als 24 Zeichen. Bitte in den Add-on-Optionen setzen.")
    if not options.get("kleinanzeigen_email") or not options.get("kleinanzeigen_password"):
        LOG.warning("Kleinanzeigen E-Mail/Passwort fehlen in den Add-on-Optionen")
    jobs = Jobs(options)
    jobs.load()
    for app, port in ((build_api(jobs, token), API_PORT), (build_ingress(jobs), INGRESS_PORT)):
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
    LOG.info("API auf Port %s, Panel auf Port %s", API_PORT, INGRESS_PORT)
    await jobs.worker()


if __name__ == "__main__":
    asyncio.run(main())
