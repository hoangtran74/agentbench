# Run the YouTube AI Control Console locally (Windows PowerShell).
# Creates/uses .venv next to this script, installs requirements once,
# then starts Streamlit via main.py on http://localhost:8000
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
}
.\.venv\Scripts\python.exe .\main.py
