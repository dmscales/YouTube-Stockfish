"""Lead finder website: one small stdlib server + one HTML page.

  python3 -m leadfinder.web            -> http://127.0.0.1:8000

Environment:
  YOUTUBE_API_KEY       YouTube Data API key (or set it on the Settings tab)
  LEADFINDER_PASSWORD   Require this password (any username). Set it whenever the site is public.
  HOST / PORT           Bind address (default 127.0.0.1:8000; hosts like Render set PORT)
  LEADFINDER_DATA       Folder for lists, opt-outs and quota log (default ./leads)
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import hmac
import io
import json
import os
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .cli import COLUMNS, _load_env_file, build_parser, run
from .website import SiteCrawler
from .youtube import YouTube, YouTubeError

STATIC = Path(__file__).parent / "static"
DATA = Path(os.environ.get("LEADFINDER_DATA", "leads"))
SUPPRESS = DATA / "suppress.txt"
QUOTA_FILE = DATA / ".quota.json"
ENV_FILE = Path(".env.local")
DAILY_QUOTA = 10_000
STATUSES = ("new", "contacted", "replied", "client", "not interested")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]
    return s or "leads"


def pacific_today() -> str:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # no tz database: approximate
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=8)).strftime("%Y-%m-%d")


class Quota:
    """Units used today (YouTube resets quota at midnight Pacific)."""

    lock = threading.Lock()

    @classmethod
    def used(cls) -> int:
        try:
            d = json.loads(QUOTA_FILE.read_text())
            return d.get("used", 0) if d.get("day") == pacific_today() else 0
        except (OSError, ValueError):
            return 0

    @classmethod
    def add(cls, units: int) -> None:
        with cls.lock:
            DATA.mkdir(parents=True, exist_ok=True)
            QUOTA_FILE.write_text(json.dumps({"day": pacific_today(), "used": cls.used() + units}))


class Job:
    def __init__(self, params: dict, out: Path):
        self.params, self.out = params, out
        self.rows: list[dict] = []
        self.log: list[str] = []
        self.status = "running"
        self.error = ""
        self.units = 0
        self.started = time.time()
        self.stop = threading.Event()
        self.yt: YouTube | None = None

    def view(self, since: int = 0) -> dict:
        return {
            "status": self.status, "error": self.error, "list": self.out.stem,
            "rows": self.rows[since:], "total": len(self.rows),
            "with_email": sum(1 for r in self.rows if r["best_email"]),
            "log": self.log[-1:] if self.log else [],
            "units": self.yt.units_used if self.yt else self.units,
            "elapsed": int(time.time() - self.started), "params": self.params,
        }


JOB: Job | None = None
JOB_LOCK = threading.Lock()


def api_key() -> str:
    return os.environ.get("YOUTUBE_API_KEY", "")


def _to_int(v):
    try:
        return int(str(v).replace(",", "").strip()) if str(v).strip() else None
    except ValueError:
        return None


def start_job(p: dict) -> Job:
    global JOB
    queries = [q.strip() for q in re.split(r"[\n,]+", p.get("queries", "")) if q.strip()]
    if not queries:
        raise ValueError("Enter at least one niche or search term.")
    if not api_key():
        raise ValueError("Add your YouTube API key on the Settings tab first.")
    name = p.get("list", "").strip().lower() or slug(queries[0])
    if not NAME_RE.match(name):
        name = slug(name)
    out = DATA / f"{name}.csv"

    argv = queries + ["--out", str(out), "--max-channels", str(_to_int(p.get("max_channels")) or 50),
                      "--active-days", str(_to_int(p.get("active_days")) or 0),
                      "--max-search-pages", str(min(_to_int(p.get("pages")) or 4, 10)),
                      "--suppress", str(SUPPRESS)]
    for key, flag in (("min_subs", "--min-subs"), ("max_subs", "--max-subs")):
        if _to_int(p.get(key)) is not None:
            argv += [flag, str(_to_int(p.get(key)))]
    for key, flag in (("country", "--country"), ("region", "--region"), ("language", "--language")):
        if str(p.get(key, "")).strip():
            argv += [flag, str(p[key]).strip()]
    if p.get("require_email"):
        argv.append("--require-email")
    if p.get("via") == "channels":
        argv += ["--via", "channels"]
    args = build_parser().parse_args(argv)

    with JOB_LOCK:
        if JOB and JOB.status == "running":
            raise ValueError("A search is already running. Stop it or wait for it to finish.")
        DATA.mkdir(parents=True, exist_ok=True)
        SUPPRESS.touch(exist_ok=True)
        job = Job({**p, "queries": queries}, out)
        JOB = job

    def work():
        job.yt = YouTube(api_key())
        crawler = None if p.get("no_website") else SiteCrawler(delay=0.3)
        try:
            run(args, job.yt, crawler, log=lambda m: job.log.append(m.strip()),
                on_row=job.rows.append, should_stop=job.stop.is_set)
            job.status = "stopped" if job.stop.is_set() else "done"
        except YouTubeError as e:
            job.status, job.error = "error", str(e)
        except Exception as e:  # keep the server alive
            job.status, job.error = "error", f"{type(e).__name__}: {e}"
        finally:
            job.units = job.yt.units_used
            Quota.add(job.units)
            if job.log and "quota exhausted" in " ".join(job.log).lower():
                job.error = "Daily YouTube quota used up. Results so far are saved; it resets at midnight Pacific."

    threading.Thread(target=work, daemon=True).start()
    return job


# ---------- lists ----------

def list_path(name: str) -> Path:
    if not NAME_RE.match(name):
        raise FileNotFoundError(name)
    return DATA / f"{name}.csv"


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(path.name)
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def statuses(name: str) -> dict:
    try:
        return json.loads((DATA / f"{name}.status.json").read_text())
    except (OSError, ValueError):
        return {}


def all_lists() -> list[dict]:
    out = []
    for p in sorted(DATA.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
        if not NAME_RE.match(p.stem):
            continue
        rows = read_rows(p)
        st = statuses(p.stem)
        out.append({
            "name": p.stem, "count": len(rows), "with_email": sum(1 for r in rows if r.get("best_email")),
            "contacted": sum(1 for v in st.values() if v != "new"),
            "updated": dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return out


def save_env_key(key: str) -> None:
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    lines = [l for l in lines if not l.startswith("YOUTUBE_API_KEY=")] + [f"YOUTUBE_API_KEY={key}"]
    old = os.umask(0o077)
    try:
        ENV_FILE.write_text("\n".join(lines) + "\n")
    finally:
        os.umask(old)
    os.environ["YOUTUBE_API_KEY"] = key


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "LeadFinder/1.0"

    def log_message(self, fmt, *a):  # quiet: one line per non-poll request
        if "/api/job" not in (self.path or ""):
            super().log_message(fmt, *a)

    def _authed(self) -> bool:
        pw = os.environ.get("LEADFINDER_PASSWORD", "")
        if not pw:
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr.startswith("Basic "):
            try:
                given = base64.b64decode(hdr[6:]).decode().split(":", 1)[-1]
                if hmac.compare_digest(given, pw):
                    return True
            except Exception:
                pass
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="Lead finder"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _send(self, body: bytes, ctype: str, status=200, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(json.dumps(obj).encode(), "application/json", status)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("Request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _route(self, method: str):
        if not self._authed():
            return
        url = urlparse(self.path)
        path, qs = url.path, parse_qs(url.query)
        try:
            if method == "GET" and path == "/":
                return self._send((STATIC / "index.html").read_bytes(), "text/html; charset=utf-8",
                                  extra={"Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                         "script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"})
            if method == "GET" and path == "/api/state":
                return self._json({
                    "has_key": bool(api_key()), "quota_used": Quota.used() + (JOB.yt.units_used if JOB and JOB.yt and JOB.status == "running" else 0),
                    "quota_limit": DAILY_QUOTA, "lists": all_lists(), "statuses": STATUSES,
                    "job": JOB.view(len(JOB.rows)) if JOB else None,
                })
            if method == "GET" and path == "/api/job":
                since = int(qs.get("since", ["0"])[0])
                return self._json({"job": JOB.view(since) if JOB else None, "quota_used": Quota.used()
                                   + (JOB.yt.units_used if JOB and JOB.yt and JOB.status == "running" else 0)})
            if method == "POST" and path == "/api/search":
                job = start_job(self._body())
                return self._json({"job": job.view()})
            if method == "POST" and path == "/api/stop":
                if JOB:
                    JOB.stop.set()
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/lists/([^/]+)", path)
            if m and method == "GET":
                name = m.group(1)
                return self._json({"rows": read_rows(list_path(name)), "statuses": statuses(name)})
            if m and method == "DELETE":
                if JOB and JOB.status == "running" and JOB.out.stem == m.group(1):
                    raise ValueError("That list is being searched right now.")
                list_path(m.group(1)).unlink(missing_ok=True)
                (DATA / f"{m.group(1)}.status.json").unlink(missing_ok=True)
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/lists/([^/]+)/status", path)
            if m and method == "POST":
                name, b = m.group(1), self._body()
                list_path(name)
                if b.get("status") not in STATUSES:
                    raise ValueError("Unknown status")
                st = statuses(name)
                st[str(b.get("channel_id"))] = b["status"]
                (DATA / f"{name}.status.json").write_text(json.dumps(st))
                return self._json({"ok": True})
            m = re.fullmatch(r"/download/([^/]+)\.csv", path)
            if m and method == "GET":
                name = m.group(1)
                rows, st = read_rows(list_path(name)), statuses(name)
                buf = io.StringIO()
                w = csv.DictWriter(buf, fieldnames=COLUMNS + ["status"], extrasaction="ignore")
                w.writeheader()
                only_email = qs.get("email") == ["1"]
                for r in rows:
                    if only_email and not r.get("best_email"):
                        continue
                    w.writerow({**r, "status": st.get(r["channel_id"], "new")})
                return self._send(buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                  extra={"Content-Disposition": f'attachment; filename="{name}.csv"'})
            if path == "/api/suppress":
                if method == "GET":
                    return self._json({"text": SUPPRESS.read_text() if SUPPRESS.exists() else ""})
                if method == "POST":
                    DATA.mkdir(parents=True, exist_ok=True)
                    SUPPRESS.write_text(str(self._body().get("text", ""))[:500_000])
                    return self._json({"ok": True})
            if method == "POST" and path == "/api/key":
                key = str(self._body().get("key", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_\-]{20,100}", key):
                    raise ValueError("That doesn't look like a Google API key.")
                try:  # 1-unit check that the key works
                    YouTube(key).channels(["UC_x5XG1OV2P6uZZ5FSM9Ttw"])
                except YouTubeError as e:
                    raise ValueError(f"Google rejected that key: {e}")
                save_env_key(key)
                return self._json({"ok": True})
            self._json({"error": "Not found"}, 404)
        except FileNotFoundError:
            self._json({"error": "List not found"}, 404)
        except (ValueError, json.JSONDecodeError) as e:
            self._json({"error": str(e)}, 400)

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


def main() -> None:
    _load_env_file(ENV_FILE)
    _load_env_file(Path(".env"))
    host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("LEADFINDER_PASSWORD"):
        print("WARNING: the site is reachable from other machines with no password. "
              "Set LEADFINDER_PASSWORD so strangers can't use your API quota or read your lists.")
    DATA.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"Lead finder running on http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
