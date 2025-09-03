import os
import pathlib
import re
import shlex
import subprocess
from functools import wraps
from typing import Dict, Any, Tuple

from flask import Flask, request, Response, render_template_string, jsonify

# ----------------- configuration -----------------
# Path to the shell script. If the script is installed on PATH as `vuld`, leave default.
VULD_PATH = os.environ.get("VULD_PATH", "vuld")

# Basic Auth credentials (recommended!). If unset, no auth is required (NOT recommended for exposed servers).
AUTH_USER = os.environ.get("AUTH_USER")
AUTH_PASS = os.environ.get("AUTH_PASS")

# Optional: restrict -w (workdir) to live under this base directory. If unset, -w is allowed anywhere.
ALLOW_WORKDIR_BASE = os.environ.get("ALLOW_WORKDIR_BASE")

# Default timeout for a run (seconds). Increase if your builds can take longer.
RUN_TIMEOUT_SEC = int(os.environ.get("RUN_TIMEOUT_SEC", "1800"))  # 30 minutes

# Bind host/port
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

# ----------------- app -----------------
app = Flask(__name__)

# ----------------- auth -----------------

def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if AUTH_USER is None or AUTH_PASS is None:
            return fn(*args, **kwargs)
        auth = request.authorization
        if not auth or auth.username != AUTH_USER or auth.password != AUTH_PASS:
            return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Login"'})
        return fn(*args, **kwargs)
    return wrapper

# ----------------- validation helpers -----------------

_SLOT_RE = re.compile(r"^[1-8]$")
_PATH_RE = re.compile(r"^[\w\-./:\\]+$")
_REF_RE  = re.compile(r"^[\w\-./:@]+$")
_URL_RE  = re.compile(r"^(https?://|git@|ssh://).+", re.IGNORECASE)


def validate_inputs(data: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Validate and normalize incoming parameters. Returns (cleaned, error_message)."""
    cleaned: Dict[str, Any] = {}

    # slot
    slot_raw = (data.get("slot") or "").strip()
    slot_raw = slot_raw or "1"
    if not _SLOT_RE.match(slot_raw):
        return {}, "slot must be an integer 1..8"
    cleaned["slot"] = slot_raw

    # run_after
    run_after = str(data.get("run_after", "")).lower() in {"1", "true", "on", "yes"}
    cleaned["run_after"] = run_after

    # repo_url
    repo_url = (data.get("repo_url") or "").strip()
    if repo_url:
        if not _URL_RE.match(repo_url):
            return {}, "repo_url must be http(s), ssh, or git@ URL"
        cleaned["repo_url"] = repo_url

    # ref
    ref = (data.get("ref") or "").strip()
    if ref:
        if not _REF_RE.match(ref):
            return {}, "ref contains invalid characters"
        cleaned["ref"] = ref

    # workdir
    workdir = (data.get("workdir") or "").strip()
    if workdir:
        if not _PATH_RE.match(workdir):
            return {}, "workdir contains invalid characters"
        p = pathlib.Path(workdir).resolve()
        if ALLOW_WORKDIR_BASE:
            base = pathlib.Path(ALLOW_WORKDIR_BASE).resolve()
            try:
                p.relative_to(base)
            except Exception:
                return {}, f"workdir must be under {base}"
        if not p.exists() or not p.is_dir():
            return {}, f"workdir does not exist or is not a directory: {p}"
        cleaned["workdir"] = str(p)

    # port (serial port)
    port = (data.get("port") or "").strip()
    if port:
        if not _PATH_RE.match(port):
            return {}, "port contains invalid characters"
        cleaned["port"] = port

    # jobs
    jobs_raw = (data.get("jobs") or "").strip()
    if jobs_raw:
        if not jobs_raw.isdigit():
            return {}, "jobs must be a positive integer"
        jobs_int = int(jobs_raw)
        if jobs_int < 1 or jobs_int > 256:
            return {}, "jobs must be between 1 and 256"
        cleaned["jobs"] = str(jobs_int)

    return cleaned, ""


# ----------------- command builder -----------------

def build_command(params: Dict[str, Any]) -> list:
    cmd = [VULD_PATH]
    if params.get("repo_url"):
        cmd += ["-u", params["repo_url"]]
    if params.get("ref"):
        cmd += ["-R", params["ref"]]
    if params.get("workdir"):
        cmd += ["-w", params["workdir"]]
    if params.get("slot"):
        cmd += ["-s", params["slot"]]
    if params.get("port"):
        cmd += ["-p", params["port"]]
    if params.get("jobs"):
        cmd += ["-j", params["jobs"]]
    if params.get("run_after"):
        cmd += ["-r"]
    return cmd


# ----------------- routes -----------------

INDEX_HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>vuld web runner</title>
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 2rem; }
    form { display: grid; gap: .8rem; max-width: 720px; }
    label { display: grid; gap: .3rem; }
    input[type="text"], input[type="number"], input[type="url"] { padding: .5rem; border: 1px solid #ccc; border-radius: .5rem; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: .8rem; }
    button { padding: .7rem 1rem; border: none; border-radius: .6rem; background: #111; color: white; cursor: pointer; }
    button:disabled { opacity: .6; }
    .muted { color: #666; font-size: .9rem; }
    pre { background: #0a0a0a; color: #e6e6e6; padding: 1rem; border-radius: .6rem; overflow: auto; max-height: 70vh; }
    .ok { color: #0a7f2e; font-weight: 600; }
    .err { color: #b00020; font-weight: 600; }
    .card { border: 1px solid #eee; border-radius: .8rem; padding: 1rem; }
    /* keep stacked labels by default */
    label { display: grid; gap: .3rem; }

    /* put checkbox + text on one line */
    label:has(> input[type="checkbox"]) {
    display: inline-flex;
    align-items: center;
    gap: .5rem;
    }
    </style>
</head>
<body>
  <h1>vuld — Build & Upload (Web)</h1>
  <form method="post" action="/run">
    <div class="row">
      <label>Repo URL (optional)
        <input type="url" name="repo_url" placeholder="https://github.com/ORG/REPO.git" />
      </label>
      <label>Ref (branch/tag/commit)
        <input type="text" name="ref" placeholder="main" />
      </label>
    </div>
    <div class="row">
      <label>Workdir (optional)
        <input type="text" name="workdir" placeholder="/path/to/local/project" />
      </label>
      <label>Serial Port (optional)
        <input type="text" name="port" placeholder="auto" />
      </label>
    </div>
    <div class="row">
      <label>Slot (1..8)
        <input type="number" name="slot" min="1" max="8" value="1" />
      </label>
      <label>Make Jobs
        <input type="number" name="jobs" min="1" max="256" placeholder="auto" />
      </label>
    </div>
    <div class="row">
      <label>
      Run after upload (-r)
        <input type="checkbox" name="run_after" />
      </label>
    </div>
    <button type="submit">Run</button>
  </form>

  {% if result %}
  <h2>Result</h2>
  <div class="card">
    <div>Status: {% if result.rc == 0 %}<span class="ok">Success (0)</span>{% else %}<span class="err">Failed ({{ result.rc }})</span>{% endif %}</div>
    <div class="muted">Command: <code>{{ result.cmd }}</code></div>
  </div>
  <h3>Output</h3>
  <pre>{{ result.output }}</pre>
  {% endif %}
</body>
</html>
"""


@app.get("/")
@require_auth
def index():
    return render_template_string(INDEX_HTML)


@app.post("/run")
@require_auth
def run_form():
    data = request.form.to_dict(flat=True)
    cleaned, err = validate_inputs(data)
    if err:
        return render_template_string(INDEX_HTML, result={"rc": 2, "cmd": "", "output": f"Error: {err}"})
    cmd = build_command(cleaned)
    rc, out = execute(cmd)
    return render_template_string(INDEX_HTML, result={"rc": rc, "cmd": " ".join(map(shlex.quote, cmd)), "output": out})


@app.post("/api/run")
@require_auth
def run_api():
    data = request.get_json(silent=True) or {}
    cleaned, err = validate_inputs(data)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    cmd = build_command(cleaned)
    rc, out = execute(cmd)
    return jsonify({"ok": rc == 0, "returncode": rc, "command": cmd, "output": out})


# ----------------- execution -----------------

def execute(cmd: list) -> Tuple[int, str]:
    env = os.environ.copy()
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=RUN_TIMEOUT_SEC,
        )
        return proc.returncode, proc.stdout
    except subprocess.TimeoutExpired as e:
        try:
            # Best effort kill; subprocess.run already terminated the process tree on POSIX
            pass
        finally:
            return 124, f"Timed out after {RUN_TIMEOUT_SEC}s\n\nPartial output:\n{e.stdout or ''}"
    except FileNotFoundError:
        return 127, f"Cannot find script: {VULD_PATH}. Ensure VULD_PATH is set or 'vuld' is on PATH."
    except Exception as e:
        return 1, f"Unhandled server error: {e}"


# ----------------- main -----------------
if __name__ == "__main__":
    print(f"* Starting on http://{HOST}:{PORT} (script={VULD_PATH})")
    if AUTH_USER and AUTH_PASS:
        print("* Basic Auth enabled")
    else:
        print("* WARNING: AUTH_USER/AUTH_PASS not set. No auth required.")
    if ALLOW_WORKDIR_BASE:
        print(f"* Restricting -w to under: {ALLOW_WORKDIR_BASE}")
    app.run(host=HOST, port=PORT)
