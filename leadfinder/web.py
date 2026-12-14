"""Lead finder website: one small stdlib server + one HTML page.

  python -m leadfinder.web            -> http://127.0.0.1:8000

Environment:
  YOUTUBE_API_KEY       YouTube Data API key (or set it on the Settings tab)
  ANTHROPIC_API_KEY     Optional: Claude matching, summaries and pitch notes (or set it on the Settings tab)
  LEADFINDER_PASSWORD   Require this password (any username). Set it whenever the site is public.
  HOST / PORT           Bind address (default 127.0.0.1:8000; hosts like Render set PORT)
  LEADFINDER_DATA       Folder for lists, opt-outs and quota log (default <project>/leads)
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

from . import ai as ai_mod
from .cli import COLUMNS, _load_env_file, build_parser, finalize_args, run
from .website import SiteCrawler
from .youtube import YouTube, YouTubeError

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).parent / "static"
DATA = Path(os.environ.get("LEADFINDER_DATA") or ROOT / "leads")
SUPPRESS = DATA / "suppress.txt"
QUOTA_FILE = DATA / ".quota.json"
ENV_FILE = ROOT / ".env.local"
DAILY_QUOTA = 10_000
STATUSES = ("new", "contacted", "replied", "client", "not interested")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")
UTF8 = "utf-8"


def slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:6])[:60].strip("-") or "leads"


def pacific_today() -> str:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # no tz database (common on Windows): approximate
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=8)).strftime("%Y-%m-%d")


class Quota:
    """YouTube units used today (YouTube resets quota at midnight Pacific)."""

    lock = threading.Lock()

    @classmethod
    def used(cls) -> int:
        try:
            d = json.loads(QUOTA_FILE.read_text(encoding=UTF8))
            return d.get("used", 0) if d.get("day") == pacific_today() else 0
        except (OSError, ValueError):
            return 0

    @classmethod
    def add(cls, units: int) -> None:
        with cls.lock:
            DATA.mkdir(parents=True, exist_ok=True)
            QUOTA_FILE.write_text(json.dumps({"day": pacific_today(), "used": cls.used() + units}), encoding=UTF8)


class Job:
    def __init__(self, params: dict, out: Path, uses_ai: bool):
        self.params, self.out, self.uses_ai = params, out, uses_ai
        self.rows: list[dict] = []
        self.log: list[str] = []
        self.stats: dict = {}
        self.status = "running"
        self.error = ""
        self.units = 0
        self.started = time.time()
        self.stop = threading.Event()
        self.yt: YouTube | None = None

    def view(self, since: int = 0) -> dict:
        s = self.stats
        return {
            "status": self.status, "error": self.error, "list": self.out.stem, "ai": self.uses_ai,
            "rows": self.rows[since:], "total": len(self.rows),
            "with_email": sum(1 for r in self.rows if r["best_email"]),
            "log": self.log[-1:] if self.log else [],
            "units": self.yt.units_used if self.yt else self.units,
            "elapsed": int(time.time() - self.started),
            "screened": s.get("screened", 0), "filtered": s.get("filtered", 0), "not_fit": s.get("not_fit", 0),
            "no_email": s.get("no_email", 0), "queries": s.get("queries", []), "plan": s.get("plan"),
            "target": self.params.get("max_channels"),
        }


JOB: Job | None = None
JOB_LOCK = threading.Lock()


def yt_key() -> str:
    return os.environ.get("YOUTUBE_API_KEY", "")


def _to_int(v):
    try:
        return int(str(v).replace(",", "").replace("k", "000").strip()) if str(v or "").strip() else None
    except ValueError:
        return None


def start_job(p: dict) -> Job:
    global JOB
    describe = str(p.get("describe", "")).strip()
    offer = str(p.get("offer", "")).strip()
    if not describe:
        raise ValueError("Describe the leads you want first.")
    if not yt_key():
        raise ValueError("Add your YouTube API key on the Settings tab first.")
    ai_ok, _ = ai_mod.available()
    name = str(p.get("list", "")).strip().lower() or slug(describe)
    if not NAME_RE.match(name):
        name = slug(name)
    out = DATA / f"{name}.csv"
    target = max(1, min(_to_int(p.get("max_channels")) or 50, 2000))

    argv = ["--describe", describe, "--offer", offer, "--out", str(out), "--max-channels", str(target),
            "--suppress", str(SUPPRESS), "--min-fit", str(_to_int(p.get("min_fit")) or 70)]
    if str(p.get("active_days", "")).strip() not in ("", "auto"):
        argv += ["--active-days", str(_to_int(p.get("active_days")) or 0)]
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
    args = finalize_args(build_parser().parse_args(argv))

    with JOB_LOCK:
        if JOB and JOB.status == "running":
            raise ValueError("A search is already running. Stop it or wait for it to finish.")
        DATA.mkdir(parents=True, exist_ok=True)
        SUPPRESS.touch(exist_ok=True)
        job = Job({**p, "max_channels": target}, out, ai_ok)
        JOB = job

    def work():
        job.yt = YouTube(yt_key())
        crawler = None if p.get("no_website") else SiteCrawler(delay=0.3)
        try:
            claude = ai_mod.AI() if ai_ok else None
            run(args, job.yt, crawler, log=lambda m: job.log.append(m.strip()), on_row=job.rows.append,
                should_stop=job.stop.is_set, ai=claude, stats=job.stats)
            job.status = "stopped" if job.stop.is_set() else "done"
            if job.stats.get("quota_exhausted"):
                job.error = "YouTube's daily quota is used up. Everything found so far is saved; it resets at midnight Pacific time."
        except (YouTubeError, ai_mod.AIError, ValueError) as e:
            job.status, job.error = "error", str(e)
        except Exception as e:  # keep the server alive
            job.status, job.error = "error", f"{type(e).__name__}: {e}"
        finally:
            job.units = job.yt.units_used
            Quota.add(job.units)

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
    with path.open(newline="", encoding=UTF8) as f:
        return list(csv.DictReader(f))


def notes(name: str) -> dict[str, dict]:
    """Per-lead status / manual email / note. Older lists stored just a status string."""
    try:
        raw = json.loads((DATA / f"{name}.status.json").read_text(encoding=UTF8))
    except (OSError, ValueError):
        return {}
    return {k: (v if isinstance(v, dict) else {"status": v}) for k, v in raw.items()}


def save_notes(name: str, data: dict) -> None:
    (DATA / f"{name}.status.json").write_text(json.dumps(data), encoding=UTF8)


def all_lists() -> list[dict]:
    out = []
    for p in sorted(DATA.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
        if not NAME_RE.match(p.stem):
            continue
        rows, n = read_rows(p), notes(p.stem)
        out.append({
            "name": p.stem, "count": len(rows),
            "with_email": sum(1 for r in rows if r.get("best_email") or n.get(r["channel_id"], {}).get("email")),
            "contacted": sum(1 for v in n.values() if v.get("status", "new") != "new"),
            "updated": dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return out


def save_env_value(name: str, value: str) -> None:
    lines = ENV_FILE.read_text(encoding=UTF8).splitlines() if ENV_FILE.exists() else []
    lines = [l for l in lines if not l.startswith(f"{name}=")] + [f"{name}={value}"]
    old = os.umask(0o077)
    try:
        ENV_FILE.write_text("\n".join(lines) + "\n", encoding=UTF8)
    finally:
        os.umask(old)
    os.environ[name] = value


def ai_state() -> dict:
    ok, why = ai_mod.available()
    try:
        import anthropic  # noqa: F401
        installed = True
    except ImportError:
        installed = False
    return {"ai_on": ok, "ai_reason": why, "ai_installed": installed, "ai_model": ai_mod.MODEL}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "LeadFinder/2.0"

    def log_message(self, fmt, *a):
        # Never write to the console while serving a request: on Windows, clicking inside the
        # PowerShell window pauses console output, which would freeze every page load.
        pass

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

    def _quota_now(self) -> int:
        return Quota.used() + (JOB.yt.units_used if JOB and JOB.yt and JOB.status == "running" else 0)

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
                    "has_key": bool(yt_key()), "quota_used": self._quota_now(), "quota_limit": DAILY_QUOTA,
                    "lists": all_lists(), "statuses": STATUSES, "job": JOB.view(len(JOB.rows)) if JOB else None,
                    **ai_state(),
                })
            if method == "GET" and path == "/api/job":
                since = int(qs.get("since", ["0"])[0])
                return self._json({"job": JOB.view(since) if JOB else None, "quota_used": self._quota_now()})
            if method == "POST" and path == "/api/search":
                return self._json({"job": start_job(self._body()).view()})
            if method == "POST" and path == "/api/stop":
                if JOB:
                    JOB.stop.set()
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/lists/([^/]+)", path)
            if m and method == "GET":
                name = m.group(1)
                return self._json({"rows": read_rows(list_path(name)), "notes": notes(name)})
            if m and method == "DELETE":
                if JOB and JOB.status == "running" and JOB.out.stem == m.group(1):
                    raise ValueError("That list is being searched right now.")
                list_path(m.group(1)).unlink(missing_ok=True)
                (DATA / f"{m.group(1)}.status.json").unlink(missing_ok=True)
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/lists/([^/]+)/lead", path)
            if m and method == "POST":
                name, b = m.group(1), self._body()
                list_path(name)
                n = notes(name)
                entry = n.setdefault(str(b.get("channel_id")), {})
                if "status" in b:
                    if b["status"] not in STATUSES:
                        raise ValueError("Unknown status")
                    entry["status"] = b["status"]
                if "email" in b:
                    email = str(b["email"]).strip().lower()
                    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email):
                        raise ValueError("That doesn't look like an email address.")
                    entry["email"] = email
                if "note" in b:
                    entry["note"] = str(b["note"])[:2000]
                save_notes(name, n)
                return self._json({"ok": True})
            m = re.fullmatch(r"/download/([^/]+)\.csv", path)
            if m and method == "GET":
                name = m.group(1)
                rows, n = read_rows(list_path(name)), notes(name)
                buf = io.StringIO()
                w = csv.DictWriter(buf, fieldnames=["status", "note"] + COLUMNS, extrasaction="ignore")
                w.writeheader()
                only_email = qs.get("email") == ["1"]
                for r in rows:
                    e = n.get(r["channel_id"], {})
                    if e.get("email"):
                        r = {**r, "best_email": e["email"], "email_source": "added by you"}
                    if only_email and not r.get("best_email"):
                        continue
                    w.writerow({**r, "status": e.get("status", "new"), "note": e.get("note", "")})
                return self._send(buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                  extra={"Content-Disposition": f'attachment; filename="{name}.csv"'})
            if path == "/api/suppress":
                if method == "GET":
                    return self._json({"text": SUPPRESS.read_text(encoding=UTF8) if SUPPRESS.exists() else ""})
                if method == "POST":
                    DATA.mkdir(parents=True, exist_ok=True)
                    SUPPRESS.write_text(str(self._body().get("text", ""))[:500_000], encoding=UTF8)
                    return self._json({"ok": True})
            if method == "POST" and path == "/api/key":
                key = str(self._body().get("key", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_\-]{20,100}", key):
                    raise ValueError("That doesn't look like a Google API key.")
                try:  # 1-unit check that the key works
                    YouTube(key).channels(["UC_x5XG1OV2P6uZZ5FSM9Ttw"])
                except YouTubeError as e:
                    raise ValueError(f"Google rejected that key: {e}")
                save_env_value("YOUTUBE_API_KEY", key)
                return self._json({"ok": True})
            if method == "POST" and path == "/api/ai-key":
                key = str(self._body().get("key", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_\-]{20,200}", key):
                    raise ValueError("That doesn't look like an Anthropic API key.")
                try:
                    ai_mod.AI(api_key=key).check()  # free check, no tokens used
                except ai_mod.AIError as e:
                    raise ValueError(str(e))
                save_env_value("ANTHROPIC_API_KEY", key)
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


def lan_addresses() -> list[str]:
    """This computer's address(es) on the local network, e.g. 192.168.1.23."""
    import socket
    found: list[str] = []
    try:  # the address the OS would use to reach the internet (no packet is sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    def rank(ip: str) -> int:  # home Wi-Fi addresses first; VPN/virtual adapters last
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip):
            return 2
        return 3
    ips = [ip for ip in dict.fromkeys(found) if not ip.startswith(("127.", "169.254."))]
    return sorted(ips, key=rank)


def main(argv: list[str] | None = None) -> None:
    import argparse
    import secrets
    ap = argparse.ArgumentParser(prog="python -m leadfinder.web", description="Run the Lead Finder website.")
    ap.add_argument("--share", action="store_true",
                    help="Let other devices on your Wi-Fi (e.g. your Mac or phone) open the site, with a password")
    ap.add_argument("--port", type=int, help="Port to use (default 8000)")
    opts = ap.parse_args(argv)

    _load_env_file(ENV_FILE)
    _load_env_file(ROOT / ".env")
    port = opts.port or int(os.environ.get("PORT", "8000"))
    if opts.share:
        host = "0.0.0.0"
        if not os.environ.get("LEADFINDER_PASSWORD"):
            # Generated once and remembered in .env.local, so it stays the same every time you share.
            save_env_value("LEADFINDER_PASSWORD", secrets.token_urlsafe(8))
    else:
        host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("LEADFINDER_PASSWORD"):
        print("WARNING: the site is reachable from other machines with no password. "
              "Set LEADFINDER_PASSWORD so strangers can't use your API quota or read your lists.")
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        raise SystemExit(f"Port {port} is already in use. Close the other Lead Finder window, or add --port 8001.")
    ok, why = ai_mod.available()
    print(f"Lead finder running on http://127.0.0.1:{port}  (Ctrl+C to stop)")
    print("AI matching: on" if ok else f"AI matching: off. {why}")
    if opts.share:
        ips = lan_addresses()
        print()
        print("Open it from your Mac, phone or another computer on the same Wi-Fi:")
        for ip in ips or ["<this computer's IP address>"]:
            print(f"    http://{ip}:{port}")
        print(f"    Username: anything      Password: {os.environ['LEADFINDER_PASSWORD']}")
        if len(ips) > 1:
            print("    (Several addresses: try the first one, then the others.)")
        if os.name == "nt":
            print()
            print("If the other device just keeps loading, Windows Firewall is blocking it. Fix it once:")
            print("  1. Settings > Network & internet > Wi-Fi > your network > set it to Private.")
            print("  2. Open PowerShell as administrator and run:")
            print(f'     New-NetFirewallRule -DisplayName "Lead Finder" -Direction Inbound -Protocol TCP '
                  f'-LocalPort {port} -Action Allow -Profile Private')
            print("Don't click inside this window while using the site (it pauses it; press Esc if you did).")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
