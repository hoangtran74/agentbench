import os
import sys
import subprocess


def main():
    app_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
    # Agent Bench Apps assigns PORT/HOST for server apps; localhost keeps 8000.
    port = os.environ.get("PORT", "8000")
    host = os.environ.get("HOST", "localhost")
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        app_path,
        f"--server.port={port}",
        f"--server.address={host}",
        "--server.headless=true",
        "--browser.gatherUsageStats=false",
        "--theme.base=dark",
        "--theme.primaryColor=#7B6EF0",
        "--theme.backgroundColor=#12111F",
        "--theme.secondaryBackgroundColor=#1B1A31",
        "--theme.textColor=#EDEDF7",
    ]
    print(f"Starting YouTube AI Control Console at http://{host}:{port} ...", flush=True)
    subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main()
