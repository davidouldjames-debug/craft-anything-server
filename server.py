#!/usr/bin/env python3
"""Craft Anything real server: runs the original craft-anything-cli.

Python stdlib only. The user's API key arrives in the /rebuild request,
is passed to the CLI subprocess via environment only, lives in an
isolated per-job HOME (the CLI stores keys in its config), and that
HOME is deleted when the job finishes. The key is never logged.
"""
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLI = Path(os.environ.get(
    "CRAFT_CLI",
    ROOT / "craft-anything-cli" if (ROOT / "craft-anything-cli").exists()
    else ROOT.parent / "craft-anything-original/target/release/craft-anything-cli"))
PROJECTS = Path(os.environ.get("CRAFT_PROJECTS", ROOT / "projects"))
PORT = int(os.environ.get("PORT", "8787"))
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_TARGETS") == "1"
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "1800"))
MAX_FETCH = 3_000_000

PROVIDERS = {
    # ui provider -> (cli kind, backend name, key env var)
    "gemini": ("gemini", "Gemini (Google AI Studio)", "GEMINI_API_KEY"),
    "openrouter": ("openrouter", "OpenRouter", "OPENROUTER_API_KEY"),
    "openai": ("openai", "OpenAI", "OPENAI_API_KEY"),
    "anthropic": ("anthropic", "Claude", "ANTHROPIC_API_KEY"),
    "openai_compat": ("openai_compatible", "Custom API", "OPENAI_API_KEY"),
    "ollama": ("openai_compatible", "Ollama", "OPENAI_API_KEY"),
}

JOBS = {}
JOBS_LOCK = threading.Lock()


def cli_version():
    try:
        r = subprocess.run([str(CLI), "--version"], capture_output=True,
                           text=True, timeout=15)
        return r.stdout.strip() or r.stderr.strip()
    except Exception as e:  # noqa: BLE001
        return f"unavailable: {e}"


# ---------------------------------------------------------------- study
class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta = {}
        self.headings = []
        self.nav = []
        self.links = []
        self.text = []
        self.counts = {}
        self._tag = None
        self._in_nav = 0
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        self.counts[tag] = self.counts.get(tag, 0) + 1
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        if tag in ("nav", "header"):
            self._in_nav += 1
        if tag == "meta":
            k = a.get("name") or a.get("property")
            if k and a.get("content"):
                self.meta[k] = a["content"][:500]
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        for k in ("aria-label", "alt", "title"):
            v = (a.get(k) or "").strip()
            if 2 < len(v) < 160 and len(self.nav) < 30:
                self.nav.append(v)
        self._tag = tag

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1
        if tag in ("nav", "header") and self._in_nav:
            self._in_nav -= 1
        self._tag = None

    def handle_data(self, data):
        t = re.sub(r"\s+", " ", data).strip()
        if not t or self._skip:
            return
        if self._tag == "title":
            self.title = (self.title + " " + t).strip()
        elif self._tag in ("h1", "h2", "h3") and len(self.headings) < 20:
            self.headings.append(t[:200])
        elif self._in_nav and len(t) < 60 and len(self.nav) < 20:
            self.nav.append(t)
        if len(" ".join(self.text)) < 20000:
            self.text.append(t)


def guard_public(url):
    host = urllib.parse.urlparse(url).hostname or ""
    if ALLOW_PRIVATE:
        return
    for info in socket.getaddrinfo(host, None):
        ip = ipaddress.ip_address(info[4][0])
        # 198.18.0.0/15 is the fake-DNS range some egress proxies return
        # for public names; it is not a reachable internal network here.
        if ip in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError(f"target resolves to a non-public address: {host}")


def study(url):
    if not re.match(r"^https?://", url):
        url = "https://" + url
    guard_public(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120 Safari/537.36",
        "Accept-Language": "en,ar;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read(MAX_FETCH)
        final, status = r.geturl(), r.status
        ctype = r.headers.get("Content-Type", "")
    text = raw.decode("utf-8", "replace")
    p = PageParser()
    if "html" in ctype or "<html" in text[:2000].lower():
        p.feed(text)
    body = re.sub(r"\s+", " ", " ".join(p.text)).strip()
    if len(body) < 500:  # JS apps (e.g. YouTube): mine embedded JSON titles
        found = re.findall(r'"(?:title|label|text)":\{"runs":\[\{"text":"([^"]{3,120})"',
                           text)
        found += re.findall(r'"accessibilityLabel":"([^"]{3,160})"', text)
        extra = list(dict.fromkeys(html.unescape(f) for f in found))[:30]
        if extra:
            p.headings = (p.headings + extra)[:30]
            body = (body + " " + " · ".join(extra)).strip()
    return {
        "url": url, "finalUrl": final, "status": status,
        "contentType": ctype, "bytes": len(raw), "method": "server",
        "blocked": False, "title": html.unescape(p.title),
        "metaDesc": p.meta.get("description") or p.meta.get("og:description", ""),
        "meta": p.meta, "headings": p.headings,
        "navItems": list(dict.fromkeys(p.nav)),
        "links": list(dict.fromkeys(p.links))[:40],
        "structure": {k: p.counts[k] for k in
                      ("a", "img", "button", "input", "form", "video",
                       "section", "article", "div") if k in p.counts},
        "textSample": body[:4000], "textLength": len(body),
    }


# ---------------------------------------------------------------- jobs
def run_job(job):
    d = job["dir"]
    home = d / "home"
    home.mkdir(parents=True, exist_ok=True)
    # Minimal PATH: only the user's API backend may build, never a
    # locally installed agent CLI that happens to be on the server.
    env = dict(os.environ, HOME=str(home), PATH="/usr/local/bin:/usr/bin:/bin")
    chrome = os.environ.get("CRAFT_CHROMIUM", "/opt/meta-chromium/chrome")
    if Path(chrome).exists():  # website study needs a Chromium browser
        bindir = d / "bin"
        bindir.mkdir(exist_ok=True)
        link = bindir / "chromium"
        if not link.exists():
            link.symlink_to(chrome)
        env["PATH"] = f"{bindir}:" + env["PATH"]
    prov = PROVIDERS.get(job["provider"], PROVIDERS["gemini"])
    kind, name, key_env = prov
    if job.get("apiKey"):
        env[key_env] = job["apiKey"]
    log = job["log"]

    def emit(line):
        log.append(line.rstrip())
        job["updated"] = time.time()

    try:
        job["status"] = "configuring"
        if job.get("apiKey") or job["provider"] == "ollama":
            cmd = [str(CLI), "ai", "add", "--kind", kind, name,
                   "--format", "text"]
            if job.get("model"):
                cmd += ["--model", job["model"]]
            if job.get("baseUrl"):
                cmd += ["--base-url", job["baseUrl"]]
            if job.get("apiKey"):
                cmd += ["--key-env", key_env]
            r = subprocess.run(cmd, capture_output=True, text=True,
                               env=env, timeout=60)
            emit("$ ai add " + kind)
            emit((r.stdout or r.stderr).strip()[:2000])
            subprocess.run([str(CLI), "ai", "builder", name],
                           capture_output=True, text=True, env=env, timeout=60)
            # CLI refuses unknown-price models under its spending limit;
            # register a conservative price so the $10 limit still binds.
            model = job.get("model") or ""
            cfg = home / ".config/craft-anything/config.toml"
            if model and cfg.exists():
                with cfg.open("a") as f:
                    f.write(f'\n[ai.prices."{model}"]\n'
                            "input_per_mtok = 5.0\noutput_per_mtok = 25.0\n")
        job["status"] = "running"
        cmd = [str(CLI), "rebuild", job["target"] or "-", job["request"],
               "--unattended", "--clean-room", "--format", "jsonl",
               "--rounds", str(job.get("rounds", 1)),
               "--projects-dir", str(d / "out")]
        if job.get("apiKey") or job["provider"] == "ollama":
            cmd += ["--backend", name]
        emit("$ craft-anything-cli rebuild " + (job["target"] or "-"))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=env)
        job["proc"] = proc
        deadline = time.time() + JOB_TIMEOUT
        for line in proc.stdout:
            if job.get("apiKey"):
                line = line.replace(job["apiKey"], "[key hidden]")
            emit(line)
            if time.time() > deadline:
                proc.kill()
                emit("TIMEOUT: job killed")
                break
        job["exitCode"] = proc.wait()
        job["status"] = "done" if job["exitCode"] == 0 else "failed"
    except Exception as e:  # noqa: BLE001
        emit(f"ERROR: {e}")
        job["status"] = "failed"
    finally:
        job.pop("apiKey", None)
        job.pop("proc", None)
        shutil.rmtree(home, ignore_errors=True)  # CLI stored the key here
        job["updated"] = time.time()


def job_files(job):
    out = job["dir"] / "out"
    files = []
    if out.exists():
        for f in sorted(out.rglob("*")):
            if f.is_file() and ".cany" not in f.parts:
                files.append({"path": str(f.relative_to(out)),
                              "size": f.stat().st_size})
    return files


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # never log bodies/keys
        print(self.command, self.path.split("?")[0])

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/health":
                return self.send_json({"ok": CLI.exists(), "cli": str(CLI),
                                       "version": cli_version()})
            if u.path in ("/doctor", "/commands"):
                r = subprocess.run([str(CLI), u.path[1:], "--format", "text"],
                                   capture_output=True, text=True, timeout=120)
                out = (r.stdout or r.stderr)
                return self.send_json({"exitCode": r.returncode,
                                       "output": out[:20000],
                                       "truncated": len(out) > 20000})
            if u.path.startswith("/jobs/") and u.path.endswith("/events"):
                return self.events(u.path.split("/")[2])
            if u.path.startswith("/jobs/"):
                job = JOBS.get(u.path.split("/")[2])
                if not job:
                    return self.send_json({"error": "no such job"}, 404)
                return self.send_json(self.job_view(job))
            if u.path == "/result":
                job = JOBS.get(q.get("job", [""])[0])
                if not job:
                    return self.send_json({"error": "no such job"}, 404)
                return self.send_json({"job": job["id"], "status": job["status"],
                                       "files": job_files(job)})
            if u.path == "/result/file":
                return self.result_file(q)
            if u.path == "/result/zip":
                return self.result_zip(q)
            return self.send_json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": str(e)}, 500)

    def job_view(self, job):
        return {"id": job["id"], "status": job["status"],
                "exitCode": job.get("exitCode"), "log": job["log"][-200:],
                "files": job_files(job)}

    def events(self, jid):
        job = JOBS.get(jid)
        if not job:
            return self.send_json({"error": "no such job"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        sent = 0
        while True:
            while sent < len(job["log"]):
                self.wfile.write(f"data: {json.dumps(job['log'][sent])}\n\n".encode())
                sent += 1
            self.wfile.flush()
            if job["status"] in ("done", "failed"):
                self.wfile.write(
                    f"event: end\ndata: {json.dumps(job['status'])}\n\n".encode())
                return
            time.sleep(1)

    def result_file(self, q):
        job = JOBS.get(q.get("job", [""])[0])
        rel = q.get("path", [""])[0]
        if not job or not rel:
            return self.send_json({"error": "job and path required"}, 400)
        base = (job["dir"] / "out").resolve()
        f = (base / rel).resolve()
        if base not in f.parents or not f.is_file():
            return self.send_json({"error": "no such file"}, 404)
        data = f.read_bytes()
        ctype = ("text/html; charset=utf-8" if f.suffix == ".html"
                 else "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def result_zip(self, q):
        job = JOBS.get(q.get("job", [""])[0])
        if not job:
            return self.send_json({"error": "no such job"}, 404)
        out = job["dir"] / "out"
        zpath = job["dir"] / "result.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(out))
        data = zpath.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Disposition",
                         'attachment; filename="craft-result.zip"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            data = self.body_json()
            if u.path == "/study":
                return self.send_json(study(str(data.get("url", "")).strip()))
            if u.path == "/rebuild":
                jid = uuid.uuid4().hex[:12]
                d = PROJECTS / jid
                d.mkdir(parents=True, exist_ok=True)
                job = {"id": jid, "dir": d, "status": "queued", "log": [],
                       "target": str(data.get("target", "")).strip(),
                       "request": str(data.get("request", "")).strip(),
                       "provider": str(data.get("provider", "gemini")),
                       "apiKey": str(data.get("apiKey", "")).strip(),
                       "model": str(data.get("model", "")).strip(),
                       "baseUrl": str(data.get("baseUrl", "")).strip(),
                       "rounds": int(data.get("rounds", 1)),
                       "updated": time.time()}
                if not job["request"]:
                    return self.send_json({"error": "request required"}, 400)
                with JOBS_LOCK:
                    JOBS[jid] = job
                threading.Thread(target=run_job, args=(job,),
                                 daemon=True).start()
                return self.send_json({"job": jid, "status": "queued"})
            return self.send_json({"error": "not found"}, 404)
        except urllib.error.HTTPError as e:
            return self.send_json({"error": f"fetch failed: HTTP {e.code}",
                                   "blocked": True}, 502)
        except Exception as e:  # noqa: BLE001
            return self.send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    PROJECTS.mkdir(parents=True, exist_ok=True)
    print(f"craft-server on :{PORT} cli={CLI} exists={CLI.exists()}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
