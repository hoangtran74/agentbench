"""Local ZipVoice/Maya1 runner adapters.

No model URL, hash, or upstream API is invented here. A runner is a
user-configured local command (ZIPVOICE_RUNNER_CMD / MAYA1_RUNNER_CMD)
that receives a request JSON file ({request_json} placeholder) and
writes a result JSON manifest ({result_json} placeholder, also passed
in the request). Unconfigured -> None -> plain 503, no substitute.
"""
import importlib.util, json, os, shlex, shutil, subprocess, sys, tempfile


def detected_local_runner(kind, workspace):
    """Honest local detection only: a runner script the user placed at
    a documented workspace path (speaking this module's request/result
    JSON contract), an installed package, an executable on PATH, or a
    non-empty local model dir. Nothing is downloaded or invented, and
    a bare package/executable is reported, never auto-run with an
    assumed upstream API."""
    kind_l = kind.lower()
    scripts = [os.path.join(workspace, "apps", "media_studio", "tools",
                            f"{kind_l}_runner.py"),
               os.path.join(workspace, "apps", "media_studio", "models",
                            kind_l, "runner.py"),
               os.path.join(workspace, "tools", f"{kind_l}_runner.py"),
               os.path.join(workspace, "data", "models", kind_l, "runner.py"),
               os.path.join(workspace, f"{kind_l}_runner.py")]
    script = next((x for x in scripts if os.path.isfile(x)), None)
    model_dir = os.path.join(workspace, "apps", "media_studio", "models",
                             kind_l)
    _legacy_model_dir = os.path.join(workspace, "data", "models", kind_l)
    if not (os.path.isdir(model_dir) and os.listdir(model_dir)) and \
            os.path.isdir(_legacy_model_dir) and os.listdir(_legacy_model_dir):
        model_dir = _legacy_model_dir
    return {
        "runner_script": script,
        "package_installed": importlib.util.find_spec(kind_l) is not None,
        "executable": shutil.which(kind_l),
        "model_dir": model_dir,
        "model_dir_present": os.path.isdir(model_dir)
        and bool(os.listdir(model_dir)),
    }


def _make(kind, clean_env, workspace, log):
    cmd_tmpl = clean_env(f"{kind}_RUNNER_CMD")
    if not cmd_tmpl:
        # Auto-configure ONLY a user-placed local runner script that
        # follows the documented request/result JSON contract above.
        script = detected_local_runner(kind, workspace)["runner_script"]
        if script:
            cmd_tmpl = (shlex.quote(sys.executable) + " "
                        + shlex.quote(script) + " --request {request_json}")
            if log:
                log("AUDIO", f"{kind} runner auto-configured from local "
                             f"script {script}")
    model_dir = clean_env(f"{kind}_MODEL_DIR") or \
        detected_local_runner(kind, workspace)["model_dir"]
    if not cmd_tmpl:
        return None
    try:
        timeout = int(clean_env(f"{kind}_TIMEOUT_SECONDS", "900") or 900)
    except ValueError:
        timeout = 900

    def run(request):
        if not os.path.isdir(model_dir) or not os.listdir(model_dir):
            raise RuntimeError(
                f"{kind} model dir {model_dir} is missing/empty; "
                f"provision the model there or set {kind}_MODEL_DIR")
        with tempfile.TemporaryDirectory() as td:
            req_p, res_p = os.path.join(td, "request.json"), os.path.join(td, "result.json")
            request = {**request, "model_dir": model_dir, "result_json": res_p}
            with open(req_p, "w", encoding="utf-8") as f:
                json.dump(request, f)
            argv = [a.replace("{request_json}", req_p).replace("{result_json}", res_p)
                    for a in shlex.split(cmd_tmpl)]
            if not any(req_p in a for a in argv):
                argv.append(req_p)
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=timeout)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"{kind} runner exited {proc.returncode}: "
                    f"{(proc.stderr or proc.stdout or '')[-500:]}")
            with open(res_p, encoding="utf-8") as f:
                return json.load(f)

    if kind == "ZIPVOICE":
        def zipvoice_runner(text, sample_path, out_dir, takes, sample_text="", language=""):
            result = run({"text": text, "sample_path": sample_path,
                          "sample_text": sample_text, "language": language,
                          "out_dir": out_dir, "takes": takes})
            return result.get("takes", result) if isinstance(result, dict) else result
        return zipvoice_runner

    def maya1_runner(text, description, emotion_tags, out_path):
        result = run({"text": text, "description": description,
                      "emotion_tags": emotion_tags, "out_path": out_path})
        return result if isinstance(result, dict) else {"path": out_path}
    return maya1_runner


def make_voice_runners(clean_env, workspace, log_console):
    return {
        "zipvoice_runner": _make("ZIPVOICE", clean_env, workspace, log_console),
        "maya1_runner": _make("MAYA1", clean_env, workspace, log_console),
    }
