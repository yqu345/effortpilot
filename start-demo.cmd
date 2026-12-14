@echo off
setlocal
cd /d "%~dp0"
python -m effortpilot serve --config examples/effortpilot.toml --port 0 --open
if errorlevel 1 pause
