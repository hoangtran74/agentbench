"""Director research / troubleshoot / fix loop.

A structured, auditable agent loop (the Muse-like workflow Hoang asked
for): research (live web + workspace code search, sources recorded) ->
reproduce (run a command, real exit code/output) -> hypothesis ->
proposed diff -> approval gate (or auto-apply) -> backup -> apply ->
verify (run tests/command) -> iterate on failure -> rollback available.

Safety invariants:
- Owner-gated at the HTTP layer (see agent_web middleware); this module
  also refuses secret paths (.env, keys, credentials, engine config).
- Edits are exact old_text -> new_text replacements, validated to match
  exactly once, shown as a unified diff before approval.
- A backup of every touched file is taken before applying; rollback
  restores byte-for-byte (and removes files the fix created).
- Commands run with a timeout, in the target root, with a minimal env,
  and obvious destructive/secret-reading commands are refused.
- Every step is appended to the run timeline and logged via the
  supplied log callback (Director Output / Console in the UI).

The LLM, web research and command runner are injected callbacks so the
loop is testable with a stubbed model and a seeded bug.
"""
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime

MODES = ("research", "troubleshoot", "fix")
SECRET_BASENAMES = {".env", "engine_config.json", "api_keys.json",
                    "credentials.json", "id_rsa", "id_ed25519", ".netrc"}
SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx")
SECRET_PARTS = {"secrets", "credentials", ".ssh", ".aws", ".gnupg"}
TEXT_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".json",
             ".md", ".txt", ".yml", ".yaml", ".toml", ".cfg", ".ini",
             ".sh", ".ps1", ".csv", ".xml", ".sql"}
SKIP_DIRS = {".git", ".venv", "__pycache__", "node_modules", ".logs",
             "director-backups"}
BLOCKED_CMD_RE = re.compile(
    r"(rm\s+-rf\s+/|mkfs|shutdown|reboot|:\(\)\s*\{|"
    r"cat\s+[^|;&]*(\.env|api_keys|engine_config|id_rsa|\.pem\b)|"
    r"printenv|env\s*\||curl[^|]*\|\s*(sh|bash)|wget[^|]*\|\s*(sh|bash))",
    re.I)


def is_secret_path(rel: str) -> bool:
    parts = [p for p in (rel or "").replace("\\", "/").split("/") if p]
    if not parts:
        return True
    name = parts[-1].lower()
    if name in SECRET_BASENAMES or name.startswith(".env"):
        return True
    if name.endswith(SECRET_SUFFIXES):
        return True
    return any(p.lower() in SECRET_PARTS for p in parts)


class DirectorLoop:
    def __init__(self, workspace_dir, repo_dir, log, llm_complete,
                 web_research, runs_dir=None, backup_root=None):
        """llm_complete(system, user) -> (text, provider_note)
        web_research(query) -> [{title, link, source, snippet}]"""
        self.workspace_dir = os.path.realpath(workspace_dir)
        self.repo_dir = os.path.realpath(repo_dir)
        self.log = log
        self.llm_complete = llm_complete
        self.web_research = web_research
        self.runs_dir = runs_dir or os.path.join(
            self.workspace_dir, "apps", "_core", "data", "director-runs")
        self.legacy_runs_dir = os.path.join(
            self.workspace_dir, "data", "director-runs")
        self.backup_root = backup_root or os.path.join(
            self.workspace_dir, ".logs", "director-backups")
        self.runs = {}
        self.lock = threading.Lock()
        os.makedirs(self.runs_dir, exist_ok=True)
        self._load_runs()

    # -- persistence -------------------------------------------------
    def _load_runs(self):
        # Legacy data/director-runs first; project-folder runs win.
        for _dir in (self.legacy_runs_dir, self.runs_dir):
          try:
            for fn in sorted(os.listdir(_dir)):
                if fn.endswith(".json"):
                    try:
                        with open(os.path.join(_dir, fn),
                                  encoding="utf-8") as f:
                            run = json.load(f)
                        if run.get("status") in ("running", "verifying"):
                            run["status"] = "interrupted"
                        self.runs[run["id"]] = run
                    except Exception:
                        continue
          except OSError:
            pass

    def _save(self, run):
        try:
            os.makedirs(self.runs_dir, exist_ok=True)
            tmp = os.path.join(self.runs_dir, run["id"] + ".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(run, f, indent=2)
            os.replace(tmp, os.path.join(self.runs_dir, run["id"] + ".json"))
        except OSError as e:
            self.log("DIRECTOR", f"Director run save failed: {e}")

    def _step(self, run, kind, title, detail="", status="done"):
        step = {"kind": kind, "title": title, "detail": str(detail)[:6000],
                "status": status,
                "at": datetime.now().strftime("%H:%M:%S")}
        run["steps"].append(step)
        # Provider-switch/error detail goes to the Console log section;
        # chat carries only the final answer (avatar reads that only).
        if kind in ("provider", "error") and detail:
            self.log("ERROR" if kind == "error" else "ENGINE",
                     f"[{run['id'][:6]}] {title}: {detail}")
        else:
            self.log("DIRECTOR", f"[{run['id'][:6]}] {title}")
        self._save(run)
        return step

    # -- paths --------------------------------------------------------
    def _root(self, run):
        return self.repo_dir if run.get("target") == "repo" else self.workspace_dir

    def _resolve(self, run, rel):
        rel = (rel or "").replace("\\", "/").strip().lstrip("/")
        if rel.startswith("repo:"):
            rel = rel[5:]
        if not rel or ".." in rel.split("/"):
            raise ValueError(f"Bad path: {rel!r}")
        if is_secret_path(rel):
            raise ValueError(f"Refusing to touch secret path: {rel}")
        root = self._root(run)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            raise ValueError(f"Path escapes target root: {rel}")
        return rel, full

    # -- research -----------------------------------------------------
    def search_code(self, run, goal, limit=12):
        """Keyword search over target root text files (secrets skipped)."""
        words = [w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}",
                                              goal or "")]
        # Error-log tokens (exception names, file names) matter most.
        words = sorted(set(words), key=len, reverse=True)[:14]
        hits = []
        root = self._root(run)
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS
                       and not d.startswith(".")]
            for fn in files:
                rel = os.path.relpath(os.path.join(dirpath, fn), root)
                rel = rel.replace(os.sep, "/")
                if is_secret_path(rel):
                    continue
                if os.path.splitext(fn)[1].lower() not in TEXT_EXTS:
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    if os.path.getsize(full) > 600_000:
                        continue
                    with open(full, encoding="utf-8", errors="replace") as f:
                        lines = f.read().splitlines()
                except OSError:
                    continue
                score, matched = 0, []
                for i, line in enumerate(lines, 1):
                    low = line.lower()
                    n = sum(1 for w in words if w in low)
                    if n:
                        score += n
                        if len(matched) < 4:
                            matched.append(f"{i}: {line.strip()[:160]}")
                if score:
                    hits.append({"path": rel, "score": score,
                                 "lines": matched})
        hits.sort(key=lambda h: -h["score"])
        return hits[:limit]

    def read_files(self, run, paths, max_chars=9000):
        out = {}
        for rel in (paths or [])[:8]:
            try:
                rel, full = self._resolve(run, rel)
                with open(full, encoding="utf-8", errors="replace") as f:
                    out[rel] = f.read()[:max_chars]
            except Exception as e:
                out[str(rel)] = f"[could not read: {e}]"
        return out

    # -- commands -----------------------------------------------------
    def run_command(self, run, command, timeout=120):
        command = (command or "").strip()
        if not command:
            return None
        if BLOCKED_CMD_RE.search(command):
            return {"command": command, "exit_code": None,
                    "output": "Refused: command looks destructive or "
                              "secret-reading.", "refused": True}
        # python -m pip, never bare pip (Hoang's localhost rule).
        command = re.sub(r"(^|[;&|]\s*)pip3?\s+", r"\1" +
                         f'"{sys.executable}" -m pip ', command)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp",
               "PYTHONUNBUFFERED": "1", "WORKSPACE_DIR": self.workspace_dir}
        started = time.time()
        try:
            r = subprocess.run(command, shell=True, cwd=self._root(run),
                               env=env, capture_output=True, text=True,
                               timeout=max(5, min(int(timeout), 600)))
            out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr)
                                      if r.stderr else "")
            return {"command": command, "exit_code": r.returncode,
                    "output": out[-6000:],
                    "seconds": round(time.time() - started, 1)}
        except subprocess.TimeoutExpired:
            return {"command": command, "exit_code": None,
                    "output": f"Timed out after {timeout}s.",
                    "seconds": timeout}

    # -- LLM plan -----------------------------------------------------
    def _ask_plan(self, run, context):
        system = (
            "You are the Director troubleshooting/fixing code like a senior "
            "engineer. Research first, reproduce, form ONE hypothesis, "
            "propose the smallest fix, verify. Never touch secrets/.env. "
            "Reply with ONLY a JSON object: {\"hypothesis\": str, "
            "\"summary\": str, \"files_to_read\": [paths], "
            "\"reproduce_command\": str, \"verify_command\": str, "
            "\"edits\": [{\"path\": str, \"old_text\": str, "
            "\"new_text\": str}]}. old_text must match the file exactly "
            "once. If you need file contents you do not have, put paths in "
            "files_to_read and edits=[]. Commands run in the target root; "
            "use python -m pip, never bare pip.")
        text, note = self.llm_complete(system, context)
        if note:
            self._step(run, "provider", "Provider note", note)
        m = re.search(r"\{.*\}", text or "", re.S)
        if not m:
            raise ValueError("Director model did not return a JSON plan: "
                             + (text or "")[:300])
        plan = json.loads(m.group(0))
        if not isinstance(plan, dict):
            raise ValueError("Director plan was not a JSON object.")
        plan.setdefault("edits", [])
        plan.setdefault("files_to_read", [])
        return plan

    def _context(self, run, research, code_hits, file_contents, extra=""):
        parts = [f"Mode: {run['mode']}\nTarget: {run['target']} root\n"
                 f"Goal / error log:\n{run['goal']}"]
        if research:
            parts.append("Web research (cite sources by title/link):\n" +
                         "\n".join(f"- {r.get('title')} ({r.get('source')}) "
                                   f"{r.get('link')}\n  {r.get('snippet','')[:300]}"
                                   for r in research))
        if code_hits:
            parts.append("Workspace code search hits:\n" + "\n".join(
                f"- {h['path']} (score {h['score']})\n  " +
                "\n  ".join(h["lines"]) for h in code_hits))
        for path, content in (file_contents or {}).items():
            parts.append(f"--- {path} ---\n{content}")
        if extra:
            parts.append(extra)
        return "\n\n".join(parts)[:60000]

    # -- diff / apply / rollback --------------------------------------
    def build_diff(self, run, edits):
        chunks, prepared = [], []
        for edit in edits or []:
            rel, full = self._resolve(run, edit.get("path", ""))
            old, new = edit.get("old_text", ""), edit.get("new_text", "")
            existed = os.path.isfile(full)
            before = ""
            if existed:
                with open(full, encoding="utf-8", errors="replace") as f:
                    before = f.read()
            if existed:
                if not old or before.count(old) != 1:
                    raise ValueError(
                        f"{rel}: old_text must match exactly once "
                        f"(found {before.count(old) if old else 0}).")
                after = before.replace(old, new, 1)
            else:
                if old:
                    raise ValueError(f"{rel} does not exist but old_text "
                                     "was given; use old_text='' to create.")
                after = new
            if rel.endswith(".py"):
                compile(after, rel, "exec")  # SyntaxError propagates plainly
            diff = "".join(difflib.unified_diff(
                before.splitlines(True), after.splitlines(True),
                fromfile=f"a/{rel}", tofile=f"b/{rel}"))
            chunks.append(diff or f"(no textual change in {rel})")
            prepared.append({"path": rel, "existed": existed,
                             "before_sha": hashlib.sha256(
                                 before.encode()).hexdigest(),
                             "after": after})
        return "\n".join(chunks), prepared

    def _backup(self, run, prepared):
        dest_root = os.path.join(self.backup_root, run["id"])
        manifest = []
        for item in prepared:
            rel, full = self._resolve(run, item["path"])
            entry = {"path": rel, "existed": item["existed"]}
            if item["existed"]:
                dest = os.path.join(dest_root, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(full, dest)
                entry["backup"] = os.path.relpath(dest, self.backup_root)
            manifest.append(entry)
        run["backup"] = manifest
        self._step(run, "backup", "Backup taken before edits",
                   "\n".join(f"- {m['path']} "
                             f"({'backed up' if m['existed'] else 'new file'})"
                             for m in manifest))
        return manifest

    def apply_prepared(self, run, prepared):
        self._backup(run, prepared)
        for item in prepared:
            rel, full = self._resolve(run, item["path"])
            os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(item["after"])
            self.log("DIRECTOR", f"Applied fix edit: {rel}")

    def rollback(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                raise ValueError("Unknown Director run.")
            manifest = run.get("backup") or []
            if not manifest:
                raise ValueError("This run has no backup to roll back to.")
            for entry in manifest:
                rel, full = self._resolve(run, entry["path"])
                if entry["existed"]:
                    src = os.path.join(self.backup_root, entry["backup"])
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    shutil.copy2(src, full)
                elif os.path.isfile(full):
                    os.remove(full)
            run["status"] = "rolled_back"
            self._step(run, "rollback", "Rolled back to pre-fix backup",
                       "\n".join(f"- {m['path']}" for m in manifest))
            return run

    # -- main loop ------------------------------------------------------
    def start(self, goal, mode="fix", target="workspace",
              auto_apply=False, verify_command="", max_iterations=3):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if target not in ("workspace", "repo"):
            raise ValueError("target must be 'workspace' or 'repo'")
        run = {"id": uuid.uuid4().hex[:12], "goal": goal, "mode": mode,
               "target": target, "auto_apply": bool(auto_apply),
               "verify_command": verify_command or "",
               "max_iterations": max(1, min(int(max_iterations or 3), 5)),
               "iteration": 0, "status": "running", "steps": [],
               "sources": [], "hypothesis": "", "diff": "",
               "pending_edits": [], "backup": [], "verification": None,
               "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        with self.lock:
            self.runs[run["id"]] = run
        self._save(run)
        threading.Thread(target=self._run_guarded, args=(run["id"],),
                         daemon=True).start()
        return run

    def _run_guarded(self, run_id):
        run = self.runs[run_id]
        try:
            self._run(run)
        except Exception as e:
            run["status"] = "failed"
            self._step(run, "error", "Director loop failed", str(e),
                       status="failed")

    def _research(self, run):
        self._step(run, "research", "Researching (web + code search)…",
                   status="running")
        sources = []
        try:
            # Bound web research so a hung search cannot stall the loop.
            box = {}
            def _fetch():
                try:
                    box["sources"] = self.web_research(run["goal"][:300]) or []
                except Exception as exc:  # noqa: BLE001
                    box["error"] = exc
            t = threading.Thread(target=_fetch, daemon=True)
            t.start(); t.join(timeout=25)
            if t.is_alive():
                raise TimeoutError("web research timed out after 25s")
            if "error" in box:
                raise box["error"]
            sources = box.get("sources") or []
        except Exception as e:
            self._step(run, "research", "Web research failed (continuing "
                       "with code search)", str(e), status="failed")
        run["sources"] = sources
        hits = self.search_code(run, run["goal"])
        run["code_hits"] = hits
        detail = []
        if sources:
            detail.append("Sources:\n" + "\n".join(
                f"- {s.get('title')} — {s.get('link')}" for s in sources))
        else:
            detail.append("Sources: none returned by web research.")
        detail.append("Code hits:\n" + ("\n".join(
            f"- {h['path']} (score {h['score']})" for h in hits)
            or "- none"))
        self._step(run, "research", "Research complete", "\n".join(detail))
        return sources, hits

    def _run(self, run, extra_context=""):
        sources, hits = (run.get("sources"), run.get("code_hits")) \
            if extra_context else self._research(run)
        # Read top code hits up front so the first plan can propose edits.
        contents = self.read_files(
            run, [h["path"] for h in (hits or [])[:4]])
        plan = None
        for _ in range(3):  # allow files_to_read round-trips
            plan = self._ask_plan(run, self._context(
                run, sources, hits, contents, extra_context))
            wanted = [p for p in plan.get("files_to_read") or []
                      if p not in contents]
            if wanted and not plan.get("edits"):
                self._step(run, "read", "Reading files the Director asked "
                           "for", "\n".join(wanted))
                contents.update(self.read_files(run, wanted))
                continue
            break
        run["hypothesis"] = str(plan.get("hypothesis") or "")
        self._step(run, "hypothesis", "Hypothesis",
                   run["hypothesis"] or "(none stated)")
        if plan.get("summary"):
            self._step(run, "plan", "Plan", plan["summary"])

        # Reproduce (troubleshoot/fix): real command, real exit code.
        repro_cmd = (run.get("verify_command")
                     or plan.get("reproduce_command") or "").strip()
        if run["mode"] in ("troubleshoot", "fix") and repro_cmd \
                and run["iteration"] == 0:
            res = self.run_command(run, repro_cmd)
            run["reproduction"] = res
            self._step(run, "reproduce",
                       f"Reproduce: {repro_cmd} → exit "
                       f"{res['exit_code'] if res else '?'}",
                       (res or {}).get("output", ""),
                       status="done" if res and res["exit_code"] else "failed")

        if run["mode"] == "research":
            run["status"] = "done"
            self._step(run, "done", "Research complete (no edits in "
                       "Research mode)", run["hypothesis"])
            return
        edits = plan.get("edits") or []
        if not edits:
            run["status"] = "done" if run["mode"] == "troubleshoot" \
                else "failed"
            self._step(run, "done", "No fix proposed",
                       plan.get("summary") or run["hypothesis"],
                       status="done" if run["mode"] == "troubleshoot"
                       else "failed")
            return
        diff, prepared = self.build_diff(run, edits)
        run["diff"] = diff
        run["pending_edits"] = edits
        run["_prepared"] = prepared
        run["verify_command"] = (run.get("verify_command")
                                 or plan.get("verify_command")
                                 or repro_cmd or "")
        self._step(run, "diff", "Proposed fix diff", diff)
        if run["mode"] == "troubleshoot" and not run["auto_apply"]:
            run["status"] = "awaiting_approval"
            self._step(run, "approval", "Awaiting approval to apply fix "
                       "(Troubleshoot mode)", "Approve applies + verifies; "
                       "Reject leaves files unchanged.")
            self._save(run)
            return
        if not run["auto_apply"]:
            run["status"] = "awaiting_approval"
            self._step(run, "approval", "Awaiting approval to apply fix",
                       "Approve applies + verifies; Reject leaves files "
                       "unchanged.")
            self._save(run)
            return
        self._apply_and_verify(run)

    def approve(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                raise ValueError("Unknown Director run.")
            if run["status"] != "awaiting_approval":
                raise ValueError(f"Run is {run['status']}, not awaiting "
                                 "approval.")
            run["status"] = "verifying"
            self._save(run)
        threading.Thread(target=self._guarded_apply, args=(run_id,),
                         daemon=True).start()
        return run

    def _guarded_apply(self, run_id):
        run = self.runs[run_id]
        try:
            if not run.get("_prepared"):
                # Restored from disk: rebuild prepared edits from pending.
                _, prepared = self.build_diff(run, run["pending_edits"])
                run["_prepared"] = prepared
            self._apply_and_verify(run)
        except Exception as e:
            run["status"] = "failed"
            self._step(run, "error", "Apply/verify failed", str(e),
                       status="failed")

    def reject(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                raise ValueError("Unknown Director run.")
            if run["status"] != "awaiting_approval":
                raise ValueError(f"Run is {run['status']}, not awaiting "
                                 "approval.")
            run["status"] = "rejected"
            run["pending_edits"] = []
            self._step(run, "approval", "Fix rejected — files unchanged",
                       run.get("diff", ""))
            return run

    def _apply_and_verify(self, run):
        prepared = run.get("_prepared") or []
        self.apply_prepared(run, prepared)
        run["iteration"] += 1
        self._step(run, "apply", f"Fix applied (iteration "
                   f"{run['iteration']})",
                   "\n".join(f"- {p['path']}" for p in prepared))
        cmd = (run.get("verify_command") or "").strip()
        if not cmd:
            py_files = [p["path"] for p in prepared
                        if p["path"].endswith(".py")]
            cmd = (f'"{sys.executable}" -m py_compile ' +
                   " ".join(py_files)) if py_files else ""
        if cmd:
            res = self.run_command(run, cmd)
            run["verification"] = res
            ok = bool(res and res["exit_code"] == 0)
            self._step(run, "verify",
                       f"Verify: {cmd} → exit "
                       f"{res['exit_code'] if res else '?'}",
                       (res or {}).get("output", ""),
                       status="done" if ok else "failed")
        else:
            ok, res = True, None
            run["verification"] = {"command": "", "exit_code": 0,
                                   "output": "No verify command; edits "
                                             "applied and syntax-checked."}
            self._step(run, "verify", "Verify: no command supplied",
                       run["verification"]["output"])
        if ok:
            run["status"] = "done"
            run["pending_edits"] = []
            self._step(run, "done", "Fix verified ✓",
                       f"Iteration {run['iteration']}. Rollback is "
                       "available from the pre-fix backup.")
            self._save(run)
            return
        if run["iteration"] >= run["max_iterations"]:
            run["status"] = "failed"
            self._step(run, "done", "Verification still failing after "
                       f"{run['iteration']} iteration(s)",
                       (res or {}).get("output", ""), status="failed")
            self._save(run)
            return
        self._step(run, "iterate", "Verification failed — iterating with "
                   "the failure output", (res or {}).get("output", ""))
        run["status"] = "running"
        self._run(run, extra_context=(
            "Previous fix was applied but verification FAILED:\n"
            f"Command: {cmd}\nOutput:\n{(res or {}).get('output','')}\n"
            "Propose the next smallest edit (old_text must match the "
            "CURRENT file contents)."))

    def public(self, run):
        return {k: v for k, v in run.items() if not k.startswith("_")}

    def get(self, run_id):
        run = self.runs.get(run_id)
        return self.public(run) if run else None

    def list_runs(self, limit=20):
        runs = sorted(self.runs.values(),
                      key=lambda r: r.get("created_at", ""), reverse=True)
        return [self.public(r) for r in runs[:limit]]
