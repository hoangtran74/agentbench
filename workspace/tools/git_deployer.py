"""Git Deployer tool: assess / clone / install / run / status / stop / list.

Owner/token-gated (twelfth-batch item 13): every action refuses unless the
server operator has set AGENTBENCH_OWNER_TOKEN (or AGENTBENCH_WEB_IDE_TOKEN)
in the server environment. The token value is never read into output, never
stored, and is stripped from child-process environments. Deployments are
recorded in data/git_deployer/deployments.json (no secrets).

Running means verified: process alive AND port accepting connections.
Stdlib only; subprocesses are argv lists, never a shell.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse

_TOKEN_VARS = ("AGENTBENCH_OWNER_TOKEN", "AGENTBENCH_WEB_IDE_TOKEN")
_ENTRY_CANDIDATES = ("main.py", "agent_web.py", "app.py", "server.py")
_CLONE_TIMEOUT = 300
_INSTALL_TIMEOUT = 600


def _workspace():
    base = os.environ.get("WORKSPACE_DIR") or os.getcwd()
    return os.path.abspath(base)


def _gate():
    if any(os.environ.get(v) for v in _TOKEN_VARS):
        return None
    return {
        "ok": False,
        "error": (
            "Git deployer is disabled: it is owner/token-gated and no owner "
            "token is configured on the server (set AGENTBENCH_OWNER_TOKEN). "
            "See data/git_deployer/README.md."
        ),
        "gated": True,
    }


def _slug(name):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "").strip()).strip("-.")
    return s[:64]


def _name_from_url(url):
    path = urllib.parse.urlparse(url).path.rstrip("/")
    base = path.rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[:-4]
    return _slug(base)


def _validate_url(url):
    url = str(url or "").strip()
    if not url:
        return None, "repo_url is required"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None, "repo_url must be an https:// URL"
    if parsed.username or parsed.password:
        return None, "repo_url must not contain credentials"
    return url, None


def _app_dir(name):
    return os.path.join(_workspace(), "apps", name)


def _registry_path():
    return os.path.join(_workspace(), "data", "git_deployer", "deployments.json")


def _load_registry():
    try:
        with open(_registry_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_registry(rows):
    path = _registry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)


def _record(row):
    rows = [r for r in _load_registry() if r.get("name") != row.get("name")]
    rows.append(row)
    _save_registry(rows)
    return row


def _find(name):
    for row in _load_registry():
        if row.get("name") == name:
            return row
    return None


def _child_env(port):
    env = {k: v for k, v in os.environ.items() if k not in _TOKEN_VARS}
    env["PORT"] = str(port)
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


def _port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _port_answering(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=1.5):
            return True
    except Exception:
        return False


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _assess_dir(path):
    """Inspect an app directory without executing anything."""
    info = {"path": path, "exists": os.path.isdir(path)}
    if not info["exists"]:
        return info
    files = sorted(os.listdir(path))
    info["files"] = files[:100]
    info["file_count"] = len(files)
    for entry in _ENTRY_CANDIDATES:
        if entry in files:
            info["entry"] = entry
            info["kind"] = "python-server"
            break
    if "requirements.txt" in files:
        info["requirements"] = "requirements.txt"
        try:
            with open(os.path.join(path, "requirements.txt"), encoding="utf-8", errors="replace") as f:
                info["requirements_lines"] = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")][:50]
        except Exception:
            pass
    if "package.json" in files:
        try:
            with open(os.path.join(path, "package.json"), encoding="utf-8") as f:
                pkg = json.load(f)
            info.setdefault("kind", "node")
            info["package_name"] = pkg.get("name")
            info["start_script"] = (pkg.get("scripts") or {}).get("start")
        except Exception:
            pass
    if "Dockerfile" in files or "docker-compose.yml" in files or "compose.yml" in files:
        info["docker"] = True
    if "index.html" in files and "kind" not in info:
        info["kind"] = "static"
        info["entry"] = "index.html"
    for readme in ("README.md", "readme.md", "README.rst", "README.txt"):
        if readme in files:
            try:
                with open(os.path.join(path, readme), encoding="utf-8", errors="replace") as f:
                    info["readme_excerpt"] = f.read(2000)
            except Exception:
                pass
            break
    info.setdefault("kind", "unknown")
    return info


def _clone(url, name):
    dest = _app_dir(name)
    if os.path.isdir(dest) and os.listdir(dest):
        return {"ok": True, "already_present": True, "path": dest, "assess": _assess_dir(dest)}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    proc = subprocess.run(
        ["git", "clone", "--depth", "1", url, dest],
        capture_output=True, text=True, timeout=_CLONE_TIMEOUT,
    )
    if proc.returncode != 0:
        return {"ok": False, "error": "git clone failed", "log": (proc.stderr or proc.stdout)[-2000:]}
    return {"ok": True, "path": dest, "assess": _assess_dir(dest)}


def _install(name):
    path = _app_dir(name)
    info = _assess_dir(path)
    if not info["exists"]:
        return {"ok": False, "error": f"app not found: apps/{name} (clone first)"}
    if info.get("requirements"):
        venv = os.path.join(path, ".venv")
        py = os.path.join(venv, "bin", "python")
        if not os.path.exists(py):
            proc = subprocess.run([sys.executable, "-m", "venv", venv],
                                  capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                return {"ok": False, "error": "venv creation failed", "log": proc.stderr[-2000:]}
        proc = subprocess.run(
            [py, "-m", "pip", "install", "-r", os.path.join(path, "requirements.txt")],
            capture_output=True, text=True, timeout=_INSTALL_TIMEOUT, cwd=path,
        )
        return {"ok": proc.returncode == 0, "installed": "requirements.txt",
                "log": (proc.stdout + proc.stderr)[-2000:]}
    if info.get("kind") == "node":
        proc = subprocess.run(["npm", "install"], capture_output=True, text=True,
                              timeout=_INSTALL_TIMEOUT, cwd=path)
        return {"ok": proc.returncode == 0, "installed": "npm", "log": (proc.stdout + proc.stderr)[-2000:]}
    return {"ok": True, "installed": None, "note": "nothing to install", "assess": info}


def _run(name, repo_url, port, notes):
    path = _app_dir(name)
    info = _assess_dir(path)
    if not info["exists"]:
        return {"ok": False, "error": f"app not found: apps/{name} (clone first)"}
    existing = _find(name)
    if existing and existing.get("pid") and _pid_alive(existing["pid"]):
        return {"ok": True, "already_running": True, **_status(name)}
    if not port:
        port = next((p for p in range(8100, 8111) if _port_free(p)), None)
        if not port:
            return {"ok": False, "error": "no free port in 8100-8110"}
    if info.get("kind") == "static":
        row = _record({"name": name, "repo_url": repo_url or "", "path": path,
                       "kind": "static", "entry": "index.html", "port": None,
                       "pid": None, "status": "static", "notes": notes or "",
                       "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        return {"ok": True, "deployment": row, "note": "static app — open it in Apps viewer"}
    if info.get("kind") == "python-server":
        venv_py = os.path.join(path, ".venv", "bin", "python")
        argv = [venv_py if os.path.exists(venv_py) else sys.executable, info["entry"]]
    elif info.get("kind") == "node" and info.get("start_script"):
        argv = ["npm", "start"]
    else:
        return {"ok": False, "error": "no runnable entry point found", "assess": info}
    log_dir = os.path.join(_workspace(), "data", "git_deployer", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{name}.log")
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(argv, cwd=path, env=_child_env(port),
                                stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    row = _record({"name": name, "repo_url": repo_url or "", "path": path,
                   "kind": info["kind"], "entry": info.get("entry"), "port": port,
                   "pid": proc.pid, "status": "starting", "log": log_path,
                   "notes": notes or "",
                   "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    # Brief verification window: alive + port answering = running; alive but
    # no port yet = starting/waiting (say so honestly, with the log tail).
    for _ in range(20):
        if proc.poll() is not None:
            break
        if _port_answering(port):
            break
        time.sleep(0.5)
    status = _status(name)
    return {"ok": status["process_alive"], "deployment": row, **status}


def _log_tail(path, limit=2000):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()[-limit:]
    except Exception:
        return ""


def _status(name):
    row = _find(name)
    if not row:
        path = _app_dir(name)
        return {"ok": False, "error": f"no deployment recorded for {name}",
                "assess": _assess_dir(path)}
    alive = bool(row.get("pid")) and _pid_alive(row["pid"])
    answering = bool(row.get("port")) and _port_answering(row["port"])
    if row.get("kind") == "static":
        state = "static"
    elif alive and answering:
        state = "running"
    elif alive:
        state = "starting-or-waiting (process alive, port not answering yet)"
    else:
        state = "stopped-or-failed"
    if row.get("status") != state:
        row = dict(row, status=state,
                   updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        _record(row)
    return {"ok": True, "name": name, "state": state, "process_alive": alive,
            "port_answering": answering, "deployment": row,
            "log_tail": _log_tail(row.get("log") or "") if not answering else ""}


def _stop(name):
    row = _find(name)
    if not row or not row.get("pid"):
        return {"ok": False, "error": f"no running deployment recorded for {name}"}
    pid = int(row["pid"])
    if _pid_alive(pid):
        try:
            os.killpg(os.getpgid(pid), 15)
        except Exception:
            try:
                os.kill(pid, 15)
            except Exception:
                pass
        for _ in range(10):
            if not _pid_alive(pid):
                break
            time.sleep(0.5)
    row = dict(row, status="stopped",
               updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    _record(row)
    return {"ok": True, "name": name, "stopped_pid": pid, "deployment": row}


def run(**kwargs):
    gated = _gate()
    if gated:
        return gated
    action = str(kwargs.get("action") or "assess").lower()
    repo_url = str(kwargs.get("repo_url") or kwargs.get("url") or "").strip()
    name = _slug(kwargs.get("name") or (_name_from_url(repo_url) if repo_url else ""))
    notes = str(kwargs.get("notes") or "")
    try:
        port = int(kwargs["port"]) if kwargs.get("port") else None
    except Exception:
        port = None
    if action == "list":
        return {"ok": True, "deployments": _load_registry()}
    if not name:
        return {"ok": False, "error": "name or repo_url is required"}
    if action in ("assess", "clone", "deploy") and repo_url:
        url, err = _validate_url(repo_url)
        if err:
            return {"ok": False, "error": err}
        repo_url = url
    try:
        if action == "assess":
            path = _app_dir(name)
            if os.path.isdir(path) and os.listdir(path):
                return {"ok": True, "name": name, "assess": _assess_dir(path)}
            if not repo_url:
                return {"ok": False, "error": "app not cloned yet; pass repo_url to assess by cloning"}
            cloned = _clone(repo_url, name)
            return {"ok": cloned["ok"], "name": name, **cloned}
        if action == "clone":
            if not repo_url:
                return {"ok": False, "error": "repo_url is required to clone"}
            return {"name": name, **_clone(repo_url, name)}
        if action == "install":
            return {"name": name, **_install(name)}
        if action == "run":
            return {"name": name, **_run(name, repo_url, port, notes)}
        if action == "deploy":
            if repo_url:
                cloned = _clone(repo_url, name)
                if not cloned["ok"]:
                    return {"name": name, **cloned}
            installed = _install(name)
            if not installed["ok"]:
                return {"name": name, "stage": "install", **installed}
            return {"name": name, "installed": installed.get("installed"),
                    **_run(name, repo_url, port, notes)}
        if action == "status":
            return _status(name)
        if action == "stop":
            return _stop(name)
        return {"ok": False, "error": f"unknown action: {action}"}
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "error": f"command timed out after {exc.timeout}s",
                "name": name, "action": action}
