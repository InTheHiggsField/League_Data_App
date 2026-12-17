"""
Updates the website automatically: re-exports the site data from league.db and,
if anything changed, commits and pushes docs/ to GitHub (GitHub Pages then redeploys).

Meant to be run by Windows Task Scheduler through update_site.bat, but you can
also run it by hand:

    python update_site.py                    # export + commit + push
    python update_site.py --collect 3000     # first download up to 3000 queued matches, then export + push
    python update_site.py --ids 5000 --collect 3000
                                             # first check 5,000 players for new games, then download, export, push
    python update_site.py --no-push          # export + commit only (handy for testing)

Every run is logged to logs/update_site.log.

Safety:
  * Only the docs/ folder is ever committed. Anything else you have changed or
    staged in the repo is left alone.
  * If the export fails, nothing is committed.
  * If the API key has expired, the --collect step fails but the export and push
    still run with the data you already have.
"""

import argparse
import datetime
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
LOG_FILE = os.path.join(LOG_DIR, "update_site.log")
PY = sys.executable          # the .venv Python when started from update_site.bat


def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(args, step):
    """Runs a command in the project folder, logs its output, returns its exit code."""
    log(f"{step}: {' '.join(args)}")
    p = subprocess.run(args, cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (p.stdout + p.stderr).strip()
    for line in out.splitlines()[-15:]:          # last lines are enough to see what happened
        log(f"    {line}")
    log(f"{step}: exit code {p.returncode}")
    return p.returncode


def main():
    ap = argparse.ArgumentParser(description="Export site data and push it to GitHub")
    ap.add_argument("--ids", type=int, default=0,
                    help="check N players for new match IDs before collecting (default: 0 = skip)")
    ap.add_argument("--collect", type=int, default=0,
                    help="download up to N queued matches with Data_Gather.py before exporting (default: 0 = skip)")
    ap.add_argument("--no-push", action="store_true", help="commit but don't push")
    a = ap.parse_args()

    os.makedirs(LOG_DIR, exist_ok=True)
    log("=" * 60)
    log("update_site started")

    # 1. Optional: find new matches (round-robin over the player pool), then download them.
    if a.ids > 0:
        if run([PY, "Data_Gather.py", "ids", "--players", str(a.ids)], "ids") != 0:
            log("ids failed (expired API key?); continuing")
    if a.collect > 0:
        if run([PY, "Data_Gather.py", "matches", "--limit", str(a.collect)], "collect") != 0:
            log("collect failed (expired API key?); continuing with the data already in league.db")

    # 2. Export the site data. Stop here if it fails, so a broken export is never pushed.
    if run([PY, "export_site.py"], "export") != 0:
        log("export failed; nothing committed")
        return 1

    # 3. Commit docs/ only, and only if something changed.
    run(["git", "add", "docs"], "git add")
    changed = subprocess.run(["git", "diff", "--cached", "--quiet", "--", "docs"], cwd=HERE).returncode != 0
    if not changed:
        log("no changes in docs/; nothing to commit")
        return 0
    msg = f"Auto-update site data {datetime.date.today():%Y-%m-%d}"
    if run(["git", "commit", "-m", msg, "--", "docs"], "git commit") != 0:
        log("commit failed")
        return 1

    # 4. Push. GitHub Pages redeploys about a minute later.
    if a.no_push:
        log("--no-push given; skipping push")
        return 0
    if run(["git", "push"], "git push") != 0:
        log("push failed (no internet, or GitHub sign-in needed?); the commit is saved and will go out with the next push")
        return 1
    log("done: site data pushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
