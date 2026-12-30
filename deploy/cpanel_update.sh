#!/bin/bash
# Update the live site from GitHub. Run on the server:   bash ~/meroticket-app/deploy/cpanel_update.sh
# Backs up the database first, then pulls, installs, migrates, collects static files and restarts.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/meroticket-app}"            # the git clone
# cPanel Python app root (has passenger_wsgi.py): the clone itself on a clean install, else ~/meroticket
if [ -z "${PASSENGER_ROOT:-}" ]; then
  if [ -f "$APP_DIR/passenger_wsgi.py" ]; then PASSENGER_ROOT="$APP_DIR"; else PASSENGER_ROOT="$HOME/meroticket"; fi
fi
# cPanel names the virtualenv after the app root: ~/virtualenv/<app root>/<python version>/
# (|| true: a missing folder must not stop the script - "set -e" + pipefail would quit silently)
VENV="${VENV:-$( { ls -d "$HOME/virtualenv/$(basename "$APP_DIR")"/*/ "$HOME"/virtualenv/meroticket/*/ 2>/dev/null || true; } | head -1)}"
VENV="${VENV%/}"

if [ -z "$VENV" ] || [ ! -f "$VENV/bin/activate" ]; then
  echo "Virtualenv not found. Run with VENV=/home/merotic1/virtualenv/meroticket/3.11 bash $0"; exit 1
fi
echo "App: $APP_DIR | Python env: $VENV | Restart file: $PASSENGER_ROOT/tmp/restart.txt"
cd "$APP_DIR"
# shellcheck disable=SC1091
source "$VENV/bin/activate"

mkdir -p backups
if [ -f db.sqlite3 ]; then
  # sqlite backup API (not cp): with WAL mode the newest orders may still be in db.sqlite3-wal
  python -c "import sqlite3,sys; s=sqlite3.connect('db.sqlite3'); d=sqlite3.connect(sys.argv[1]); s.backup(d); d.close(); s.close()" \n    "backups/db-$(date +%Y%m%d-%H%M%S).sqlite3"
  ls -1t backups/db-*.sqlite3 | tail -n +21 | xargs -r rm --   # keep the last 20 backups
fi

git pull --ff-only
pip install -q -r requirements.txt
python manage.py migrate --noinput
python manage.py collectstatic --noinput -v 0
python manage.py check --deploy || true

mkdir -p "$PASSENGER_ROOT/tmp"
touch "$PASSENGER_ROOT/tmp/restart.txt"
echo "Deployed $(git log -1 --format='%h %s'). The site restarts on the next request."
