"""Git Deployer: clone, detect, install, run and Docker-deploy git repo apps.

Frameworks: Python (Django/Flask/FastAPI/plain), Node/React/Vite/Next,
PowerShell, Go, Rust, PHP, .NET, Java/Maven, Dockerfile, docker-compose.
Apps are cloned under ./deployments/<name>; PIDs/logs/containers are tracked
in deployments/.registry.json. No shell=True: commands are argv lists.
"""
import json, os, re, shlex, shutil, signal, subprocess, sys, time
from pathlib import Path


# Windows-only distributions (Mark-LVIII lists plain `pywin32` with no
# marker): no Linux build exists, so pip install -r dies on Linux.
# Skip those lines via a filtered copy; requirements.txt untouched.
_WINDOWS_ONLY_DISTS = {
    "pywin32", "pypiwin32", "pywin32-ctypes", "pywinpty", "winpty",
    "windows-curses", "comtypes", "pywinauto", "win32-setctime",
    "win32ctypes", "pywin32-system32", "pycaw", "win10toast", "wmi",
}


def _filter_requirements(req_file):
    """(path_to_install, skipped_specs) for this platform."""
    req_file = Path(req_file)
    if sys.platform == "win32" or not req_file.exists():
        return str(req_file), []
    skipped, out = [], []
    for raw in req_file.read_text(encoding="utf-8",
                                  errors="replace").splitlines():
        s = raw.strip()
        name = re.sub(r"[-_.]+", "-",
                      re.split(r"[<>=!~\[ ;]", s)[0]).lower() if s else ""
        if s and not s.startswith(("#", "-")) \
                and (name in _WINDOWS_ONLY_DISTS or name in ("core", "gui")):
            skipped.append(s)
            out.append(f"# skipped on {sys.platform} (Windows-only): {s}")
        else:
            out.append(raw)
    if not skipped:
        return str(req_file), []
    filtered = req_file.parent / ".agentbench-requirements.filtered.txt"
    try:
        filtered.write_text("\n".join(out) + "\n", encoding="utf-8")
        return str(filtered), skipped
    except Exception:
        import tempfile
        base = str(req_file.parent.resolve())
        fixed = []
        for raw in out:
            m = re.match(r"(\s*(?:-r|--requirement|-e|--editable)\s+)(\S+.*)$", raw)
            if m and not os.path.isabs(m.group(2).strip()):
                raw = m.group(1) + os.path.join(base, m.group(2).strip())
            fixed.append(raw)
        fd, tmp = tempfile.mkstemp(prefix="agentbench-requirements-",
                                   suffix=".filtered.txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(fixed) + "\n")
        return tmp, skipped


def _base():
    p = Path.cwd() / "deployments"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _slug(s):
    s = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(s or "app").strip().lower()).strip("-. ")
    return s or "app"


def _load():
    f = _base() / ".registry.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except Exception:
        return {}


def _save(reg):
    (_base() / ".registry.json").write_text(json.dumps(reg, indent=2), encoding="utf-8")


def _exe(name):
    return shutil.which(name) or name


def _cmd(cmd, cwd=None, timeout=120, env=None):
    try:
        r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, timeout=timeout,
                           capture_output=True, text=True, env=env)
        return {"ok": r.returncode == 0, "returncode": r.returncode,
                "command": " ".join(str(c) for c in cmd),
                "stdout": (r.stdout or "")[-8000:], "stderr": (r.stderr or "")[-8000:]}
    except FileNotFoundError:
        return {"ok": False, "returncode": None, "command": " ".join(map(str, cmd)),
                "error": f"Executable not found: {cmd[0]}. Install it and retry check_env."}
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "returncode": None, "command": " ".join(map(str, cmd)),
                "error": f"Timed out after {timeout}s", "stdout": (e.stdout or b"").decode(errors="ignore")[-4000:] if isinstance(e.stdout, bytes) else (e.stdout or "")[-4000:]}


def _version(name, args=("--version",)):
    path = shutil.which(name)
    if not path:
        return {"installed": False}
    r = _cmd([path, *args], timeout=10)
    out = (r.get("stdout") or r.get("stderr") or "").strip().splitlines()
    return {"installed": True, "path": path, "version": out[0] if out else ""}


def _resolve(name=None, path=None):
    if path:
        p = Path(path).expanduser()
        return (p if p.is_absolute() else Path.cwd() / p).resolve()
    if name:
        return _base() / _slug(name)
    return None


def _venv_python(p):
    for cand in (p / ".venv" / "Scripts" / "python.exe", p / ".venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


def _detect(p):
    p = Path(p)
    d = {"path": str(p), "exists": p.exists(), "frameworks": [], "entry_points": [],
         "docker": {}, "env_example_files": [], "suggested": {}}
    if not p.exists():
        return d
    names = {x.name for x in p.iterdir()} if p.is_dir() else set()
    d["top_level_files"] = sorted(names)[:60]
    d["env_example_files"] = [n for n in sorted(names) if n.startswith(".env") and n != ".env"]
    # Docker
    for df in ("Dockerfile", "dockerfile"):
        if df in names:
            text = (p / df).read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"(?im)^\s*EXPOSE\s+(\d+)", text)
            d["docker"]["dockerfile"] = df
            d["docker"]["exposed_port"] = int(m.group(1)) if m else None
            d["frameworks"].append("docker")
    for cf in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        if cf in names:
            d["docker"]["compose_file"] = cf
            if "docker-compose" not in d["frameworks"]:
                d["frameworks"].append("docker-compose")
    # Node / React
    if "package.json" in names:
        try:
            pkg = json.loads((p / "package.json").read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            pkg = {}
        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        kind = "nextjs" if "next" in deps else "react" if "react" in deps else "nodejs"
        if "vite" in deps:
            kind += "+vite"
        d["frameworks"].append(kind)
        d["node"] = {"scripts": pkg.get("scripts", {}), "dependencies": sorted(deps)[:40],
                      "package_manager": "pnpm" if "pnpm-lock.yaml" in names else "yarn" if "yarn.lock" in names else "npm"}
        d["suggested"]["install_node"] = d["node"]["package_manager"] + " install"
        for s in ("dev", "start", "serve"):
            if s in pkg.get("scripts", {}):
                d["suggested"]["run_node"] = f"{d['node']['package_manager']} run {s}"
                break
    # Python
    req = ""
    if "requirements.txt" in names:
        req = (p / "requirements.txt").read_text(encoding="utf-8", errors="ignore").lower()
    py_entries = [n for n in ("manage.py", "app.py", "main.py", "run.py", "wsgi.py", "server.py") if n in names]
    if req or "pyproject.toml" in names or "Pipfile" in names or py_entries:
        kind = "django" if "manage.py" in names or "django" in req else "fastapi" if "fastapi" in req else "flask" if "flask" in req else "python"
        d["frameworks"].append(kind)
        d["entry_points"] += py_entries
        d["suggested"]["install_python"] = "python -m venv .venv && .venv/bin/python -m pip install -r requirements.txt" if req else "python -m venv .venv && .venv/bin/python -m pip install -e ."
    # PowerShell
    ps1 = sorted(str(x.relative_to(p)) for x in list(p.glob("*.ps1")) + list(p.glob("scripts/*.ps1")))
    if ps1:
        d["frameworks"].append("powershell")
        d["entry_points"] += ps1
        d["suggested"]["run_powershell"] = f"pwsh -File {ps1[0]}"
    for marker, kind, run_hint in (("go.mod", "go", "go run ."), ("Cargo.toml", "rust", "cargo run"),
                                   ("composer.json", "php", "php -S localhost:8080"),
                                   ("pom.xml", "java-maven", "mvn spring-boot:run"),
                                   ("build.gradle", "java-gradle", "gradle bootRun")):
        if marker in names:
            d["frameworks"].append(kind)
            d["suggested"][f"run_{kind}"] = run_hint
    if any(n.endswith(".csproj") or n.endswith(".sln") for n in names):
        d["frameworks"].append("dotnet")
        d["suggested"]["run_dotnet"] = "dotnet run"
    if d["docker"]:
        d["suggested"]["docker"] = "docker build -t <name>:latest . && docker run -d -p <port>:<exposed> <name>:latest"
    if not d["frameworks"]:
        d["note"] = "No known framework markers at repo root; check subfolders/README and pass script= or command= explicitly."
    return d


def _default_command(p, det, port, script=None):
    p = Path(p)
    if script:
        s = str(script)
        if s.endswith(".ps1"):
            exe = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
            base = [exe, "-NoProfile"] + (["-ExecutionPolicy", "Bypass"] if os.name == "nt" else []) + ["-File", s]
            return base
        if s.endswith(".py"):
            return [_venv_python(p), s]
        if s.endswith((".js", ".mjs", ".cjs")):
            return [_exe("node"), s]
        if s.endswith(".sh"):
            return [_exe("bash"), s]
        return shlex.split(s, posix=(os.name != "nt"))
    fw = det["frameworks"]
    scripts = det.get("node", {}).get("scripts", {})
    if scripts and "django" not in fw:
        pm = _exe(det["node"]["package_manager"])
        name = "dev" if "dev" in scripts else "start" if "start" in scripts else None
        if name:
            cmd = [pm, "run", name]
            body = scripts[name].lower()
            if "vite" in body:
                cmd += ["--", "--host", "0.0.0.0", "--port", str(port)]
            elif "next" in body:
                cmd += ["--", "-p", str(port), "-H", "0.0.0.0"]
            return cmd
    if "django" in fw:
        return [_venv_python(p), "manage.py", "runserver", f"0.0.0.0:{port}"]
    if "fastapi" in fw:
        entry = next((e for e in det["entry_points"] if e in ("main.py", "app.py")), "main.py")
        return [_venv_python(p), "-m", "uvicorn", f"{Path(entry).stem}:app", "--host", "0.0.0.0", "--port", str(port)]
    py = [e for e in det["entry_points"] if e.endswith(".py")]
    if py:
        return [_venv_python(p), py[0]]
    ps1 = [e for e in det["entry_points"] if e.endswith(".ps1")]
    if ps1:
        return _default_command(p, det, port, script=ps1[0])
    if "go" in fw:
        return [_exe("go"), "run", "."]
    if "rust" in fw:
        return [_exe("cargo"), "run"]
    if "php" in fw:
        return [_exe("php"), "-S", f"0.0.0.0:{port}"]
    if "dotnet" in fw:
        return [_exe("dotnet"), "run"]
    if "java-maven" in fw:
        return [_exe("mvn"), "spring-boot:run"]
    return None


def _pid_alive(pid):
    if not pid:
        return False
    try:
        pid = int(pid)
    except Exception:
        return False
    if os.name == "nt":
        r = _cmd(["tasklist", "/FI", f"PID eq {pid}", "/NH"], timeout=10)
        return str(pid) in (r.get("stdout") or "")
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _stop_pid(pid):
    if not _pid_alive(pid):
        return {"ok": True, "note": "process not running"}
    if os.name == "nt":
        return _cmd(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20)
    try:
        os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
    except Exception:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception as e:
            return {"ok": False, "error": str(e)}
    for _ in range(10):
        if not _pid_alive(pid):
            break
        time.sleep(0.3)
    if _pid_alive(pid):
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
        except Exception:
            pass
    return {"ok": not _pid_alive(pid), "pid": pid}


def _tail(path, lines=100):
    try:
        return "\n".join(Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()[-int(lines):])
    except Exception as e:
        return f"(no log readable: {e})"


def run(**kwargs):
    action = str(kwargs.get("action") or "check_env").strip().lower()
    action = {"env": "check_env", "detect": "inspect", "start": "run", "compose_up": "docker_compose_up"}.get(action, action)
    name = _slug(kwargs["name"]) if kwargs.get("name") else None
    timeout = int(kwargs.get("timeout") or 0) or None
    reg = _load()
    try:
        if action == "check_env":
            tools = {t: _version(t) for t in ("git", "node", "npm", "yarn", "pnpm", "pwsh", "powershell", "docker", "go", "cargo", "php", "dotnet", "java", "mvn")}
            tools["python"] = {"installed": True, "path": sys.executable, "version": sys.version.split()[0]}
            daemon = None
            if tools["docker"]["installed"]:
                r = _cmd([_exe("docker"), "info", "--format", "{{.ServerVersion}}"], timeout=10)
                daemon = {"running": r["ok"], "server_version": (r.get("stdout") or "").strip(),
                          "hint": None if r["ok"] else "Docker CLI found but daemon not reachable: start Docker Desktop / dockerd."}
            return {"ok": True, "platform": sys.platform, "cwd": str(Path.cwd()),
                    "deployments_dir": str(_base()), "tools": tools, "docker_daemon": daemon}

        if action == "clone":
            url = str(kwargs.get("repo_url") or "").strip()
            if not re.match(r"^(https://[^\s]+|git@[^\s:]+:[^\s]+|ssh://[^\s]+)$", url):
                return {"ok": False, "error": "repo_url must be an https://, git@host:owner/repo.git or ssh:// URL with no spaces."}
            if not shutil.which("git"):
                return {"ok": False, "error": "git is not installed / not on PATH."}
            repo_name = name or _slug(url.rstrip("/").split("/")[-1].split(":")[-1].removesuffix(".git"))
            dest = _base() / repo_name
            if dest.exists() and any(dest.iterdir()) and not kwargs.get("force"):
                return {"ok": False, "error": f"{dest} already exists. Use action=pull to update, run/inspect to use it, or force=true with a new name.",
                        "name": repo_name, "path": str(dest), "detect": _detect(dest)}
            cmd = [_exe("git"), "clone"]
            if kwargs.get("branch"):
                cmd += ["--branch", str(kwargs["branch"])]
            if kwargs.get("depth"):
                cmd += ["--depth", str(int(kwargs["depth"]))]
            cmd += ["--", url, str(dest)]
            r = _cmd(cmd, timeout=timeout or 300)
            if r["ok"]:
                reg[repo_name] = {**reg.get(repo_name, {}), "name": repo_name, "repo_url": url,
                                  "path": str(dest), "branch": kwargs.get("branch"), "cloned_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                _save(reg)
            return {**r, "name": repo_name, "path": str(dest), "detect": _detect(dest) if r["ok"] else None}

        if action in ("list", "status", "docker_ps"):
            items = []
            for key, e in sorted(reg.items()):
                item = dict(e)
                item["pid_alive"] = _pid_alive(e.get("pid"))
                if e.get("path") and Path(e["path"]).exists():
                    item["frameworks"] = _detect(Path(e["path"]))["frameworks"]
                items.append(item)
            out = {"ok": True, "deployments": items, "deployments_dir": str(_base())}
            if shutil.which("docker"):
                out["docker_ps"] = _cmd([_exe("docker"), "ps", "--format", "{{.Names}} | {{.Image}} | {{.Status}} | {{.Ports}}"], timeout=15)
            return out

        # All remaining actions need a target repo
        target = _resolve(name, kwargs.get("path"))
        if target is None:
            return {"ok": False, "error": "Pass name= (a cloned deployment) or path= (local repo folder)."}
        app_name = name or _slug(target.name)
        if action != "docker_logs" and not target.exists():
            return {"ok": False, "error": f"{target} does not exist. Clone first (action=clone) or check name/path."}
        det = _detect(target) if target.exists() else {}

        if action == "inspect":
            return {"ok": True, "name": app_name, "detect": det}

        if action == "pull":
            r = _cmd([_exe("git"), "pull", "--ff-only"], cwd=target, timeout=timeout or 180)
            return {**r, "name": app_name, "detect": _detect(target)}

        if action == "install":
            results = []
            t = timeout or 600
            if kwargs.get("command"):
                results.append(_cmd(shlex.split(str(kwargs["command"]), posix=(os.name != "nt")), cwd=target, timeout=t))
            else:
                fw = det["frameworks"]
                if any(f in fw for f in ("python", "django", "flask", "fastapi")):
                    if not (target / ".venv").exists():
                        results.append(_cmd([sys.executable, "-m", "venv", ".venv"], cwd=target, timeout=180))
                    py = _venv_python(target)
                    if (target / "requirements.txt").exists():
                        install_file, skipped = _filter_requirements(
                            target / "requirements.txt")
                        r = _cmd([py, "-m", "pip", "install", "-r",
                                  install_file], cwd=target, timeout=t)
                        if skipped:
                            r["skipped_windows_only"] = skipped
                        results.append(r)
                    elif (target / "pyproject.toml").exists() or (target / "setup.py").exists():
                        results.append(_cmd([py, "-m", "pip", "install", "-e", "."], cwd=target, timeout=t))
                if det.get("node"):
                    pm = det["node"]["package_manager"]
                    results.append(_cmd([_exe(pm), "install"], cwd=target, timeout=t))
                if "go" in fw:
                    results.append(_cmd([_exe("go"), "mod", "download"], cwd=target, timeout=t))
                if "rust" in fw:
                    results.append(_cmd([_exe("cargo"), "fetch"], cwd=target, timeout=t))
                if "php" in fw and (target / "composer.json").exists():
                    results.append(_cmd([_exe("composer"), "install", "--no-interaction"], cwd=target, timeout=t))
                if "dotnet" in fw:
                    results.append(_cmd([_exe("dotnet"), "restore"], cwd=target, timeout=t))
                if not results:
                    return {"ok": False, "name": app_name, "detect": det,
                            "error": "Nothing to install detected (e.g. pure PowerShell/Docker repo), or pass command= explicitly."}
            ok = all(r["ok"] for r in results)
            reg[app_name] = {**reg.get(app_name, {}), "name": app_name, "path": str(target), "installed": ok}
            _save(reg)
            return {"ok": ok, "name": app_name, "results": results, "detect": det,
                    "env_hint": (f"Repo has {det['env_example_files']}: copy to .env and fill secrets before running." if det.get("env_example_files") else None)}

        if action == "run":
            entry = reg.get(app_name, {})
            if _pid_alive(entry.get("pid")) and not kwargs.get("force"):
                return {"ok": False, "error": f"Already running (pid {entry.get('pid')}, port {entry.get('port')}). Use stop first or force=true.", "entry": entry}
            if _pid_alive(entry.get("pid")):
                _stop_pid(entry["pid"])
            fw = det["frameworks"]
            port = int(kwargs.get("port") or (3000 if det.get("node") else 8000 if any(f in fw for f in ("python", "django", "flask", "fastapi")) else 8080))
            cmd = shlex.split(str(kwargs["command"]), posix=(os.name != "nt")) if kwargs.get("command") else _default_command(target, det, port, kwargs.get("script"))
            if not cmd:
                return {"ok": False, "name": app_name, "detect": det,
                        "error": "Could not infer a run command. Pass script= (main.py/app.ps1/server.js) or command=, or use Docker if a Dockerfile exists."}
            cmd[0] = _exe(cmd[0]) if os.sep not in str(cmd[0]) else cmd[0]
            env = {**os.environ, "PORT": str(port), "HOST": "0.0.0.0", "PYTHONUNBUFFERED": "1"}
            for k, v in (kwargs.get("env") or {}).items():
                env[str(k)] = str(v)
            log_path = _base() / f"{app_name}.log"
            try:
                with open(log_path, "a", encoding="utf-8") as log:
                    log.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} : {' '.join(map(str, cmd))} ---\n")
                    log.flush()
                    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
                    proc = subprocess.Popen(cmd, cwd=str(target), stdout=log, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, env=env, **kw)
            except FileNotFoundError:
                return {"ok": False, "error": f"Executable not found: {cmd[0]}. Run check_env / install first.", "command": cmd}
            time.sleep(1.5)
            alive = proc.poll() is None
            reg[app_name] = {**entry, "name": app_name, "path": str(target), "pid": proc.pid,
                             "port": port, "command": " ".join(map(str, cmd)), "log": str(log_path),
                             "url": f"http://localhost:{port}", "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            _save(reg)
            return {"ok": alive, "name": app_name, "pid": proc.pid, "port": port,
                    "url": f"http://localhost:{port}", "command": reg[app_name]["command"],
                    "log": str(log_path), "frameworks": fw, "recent_log": _tail(log_path, 30),
                    "note": "Verify in recent_log that it is listening; PowerShell/CLI scripts may not serve HTTP." if alive else "Process exited immediately - see recent_log; usually missing install step, .env, or wrong entry point."}

        if action == "stop":
            entry = reg.get(app_name, {})
            results = {}
            if entry.get("pid"):
                results["process"] = _stop_pid(entry["pid"])
            if entry.get("container") and shutil.which("docker"):
                results["docker"] = _cmd([_exe("docker"), "stop", entry["container"]], timeout=60)
            if not results:
                return {"ok": False, "error": f"No running pid/container recorded for '{app_name}'. Use list to see deployments."}
            entry["pid"] = None
            reg[app_name] = entry
            _save(reg)
            return {"ok": True, "name": app_name, "results": results}

        if action in ("logs", "docker_logs"):
            entry = reg.get(app_name, {})
            tail = int(kwargs.get("tail") or 100)
            if action == "docker_logs" or (entry.get("container") and not entry.get("pid")):
                if not shutil.which("docker"):
                    return {"ok": False, "error": "docker not installed."}
                container = entry.get("container") or f"{app_name}-app"
                return {**_cmd([_exe("docker"), "logs", "--tail", str(tail), container], timeout=30), "container": container}
            log_path = entry.get("log") or str(_base() / f"{app_name}.log")
            return {"ok": True, "name": app_name, "log": log_path, "logs": _tail(log_path, tail)}

        if action in ("docker_build", "docker_run", "docker_compose_up", "docker_compose_down"):
            if not shutil.which("docker"):
                return {"ok": False, "error": "Docker CLI not found. Install Docker Desktop (Win/Mac) or Docker Engine (Linux), start it, then check_env."}
            docker = _exe("docker")
            if action in ("docker_compose_up", "docker_compose_down"):
                compose_file = det.get("docker", {}).get("compose_file")
                if not compose_file:
                    return {"ok": False, "error": "No docker-compose.yml/compose.yaml at repo root.", "detect": det}
                probe = _cmd([docker, "compose", "version"], timeout=15)
                base_cmd = [docker, "compose", "-f", compose_file] if probe["ok"] else [_exe("docker-compose"), "-f", compose_file]
                sub = ["up", "-d", "--build"] if action == "docker_compose_up" else ["down"]
                r = _cmd(base_cmd + sub, cwd=target, timeout=timeout or 900)
                if r["ok"] and action == "docker_compose_up":
                    reg[app_name] = {**reg.get(app_name, {}), "name": app_name, "path": str(target), "compose_file": compose_file}
                    _save(reg)
                    r["ps"] = _cmd(base_cmd + ["ps"], cwd=target, timeout=30)
                return {**r, "name": app_name, "compose_file": compose_file}
            image = str(kwargs.get("image") or f"{app_name}:latest")
            if not det.get("docker", {}).get("dockerfile"):
                return {"ok": False, "error": "No Dockerfile at repo root. Use local run, or add a Dockerfile first.", "detect": det}
            if action == "docker_build" or kwargs.get("force") or not _cmd([docker, "image", "inspect", image], timeout=15)["ok"]:
                build = _cmd([docker, "build", "-t", image, "."], cwd=target, timeout=timeout or 900)
                if action == "docker_build" or not build["ok"]:
                    if build["ok"]:
                        reg[app_name] = {**reg.get(app_name, {}), "name": app_name, "path": str(target), "image": image}
                        _save(reg)
                    return {**build, "name": app_name, "image": image}
            port = int(kwargs.get("port") or 8080)
            container_port = int(kwargs.get("container_port") or det["docker"].get("exposed_port") or port)
            container = f"{app_name}-app"
            if kwargs.get("force"):
                _cmd([docker, "rm", "-f", container], timeout=30)
            cmd = [docker, "run", "-d", "--name", container, "-p", f"{port}:{container_port}"]
            for k, v in (kwargs.get("env") or {}).items():
                cmd += ["-e", f"{k}={v}"]
            cmd.append(image)
            r = _cmd(cmd, timeout=120)
            if r["ok"]:
                reg[app_name] = {**reg.get(app_name, {}), "name": app_name, "path": str(target),
                                 "image": image, "container": container, "port": port,
                                 "container_port": container_port, "url": f"http://localhost:{port}"}
                _save(reg)
                r["logs"] = _cmd([docker, "logs", "--tail", "30", container], timeout=30)
            return {**r, "name": app_name, "image": image, "container": container,
                    "port": port, "container_port": container_port, "url": f"http://localhost:{port}",
                    "hint": None if r["ok"] else "If name/port already in use, retry with force=true or a different port."}

        return {"ok": False, "error": f"Unknown action '{action}'. Use check_env, clone, pull, inspect, install, run, stop, logs, list, docker_build, docker_run, docker_compose_up/down, docker_logs."}
    except Exception as e:
        return {"ok": False, "action": action, "error": f"{type(e).__name__}: {e}"}
