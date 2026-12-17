@echo off
rem Runs update_site.py with the project's own Python (.venv).
rem Point Windows Task Scheduler at this file. Arguments are passed through,
rem e.g.  update_site.bat --collect 3000
cd /d "%~dp0"
".venv\Scripts\python.exe" update_site.py %*
