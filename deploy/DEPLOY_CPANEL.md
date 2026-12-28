# Deploying MeroTicket to cPanel from GitHub

Server layout after this guide:

| Path | What it is |
|---|---|
| `/home/merotic1/meroticket/` | cPanel **Python App root** (unchanged). Only its `passenger_wsgi.py` changes. |
| `/home/merotic1/meroticket-app/` | **New**: the project cloned from GitHub, with `.env`, `db.sqlite3`, `media/`, `staticfiles/` |
| `/home/merotic1/fonepay_keys/fonepay_private_key.pem` | Live FonePay RSA private key (never in Git, never in `public_html`) |
| `/home/merotic1/meroticket-backup-YYYYMMDD/` | Full copy of the old site, for rollback |

The old site keeps running until step 8, and the backup lets you switch back in one command.

---

## 0. Before you start

1. **Khalti**: in the Khalti merchant dashboard, regenerate the **live secret key** and put the new one in
   `KHALTI_SECRET_KEY` of `.env.production`. Set the website/return domain to `https://meroticket.org`.
2. **FonePay**: FonePay's live API usually only accepts requests from whitelisted server IPs. Find the server
   IP in a cPanel terminal: `curl -s ifconfig.me`. Send that IP to FonePay support if they have not whitelisted it.
3. **Google sign-in**: in Google Cloud Console → Credentials → OAuth client "MeroTicket web", add these
   authorized redirect URIs: `https://meroticket.org/auth/google/callback/` and
   `https://www.meroticket.org/auth/google/callback/`.
4. **HTTPS**: cPanel → SSL/TLS Status → make sure meroticket.org has a valid certificate (AutoSSL).
   Then cPanel → Domains → turn on **Force HTTPS Redirect** for meroticket.org.

## 1. Back up the current site (cPanel → Terminal)

```bash
cp -a ~/meroticket ~/meroticket-backup-$(date +%Y%m%d)
ls ~/meroticket-backup-*/MeroTicket/db.sqlite3      # the backup has the live database
```

## 2. Check the Python version

cPanel → **Setup Python App** → open the `meroticket` app.
The new code needs **Python 3.10 or newer** (3.11 or 3.12 recommended).
If it shows an older version, choose 3.11/3.12 there and click **Save** (this creates a new virtualenv).
Note the line at the top of that page, for example:

```
source /home/merotic1/virtualenv/meroticket/3.11/bin/activate && cd /home/merotic1/meroticket
```

You'll use the `source ...activate` part below.

## 3. Get the code from GitHub

```bash
cd ~
git clone https://github.com/bishuu07/meroticket.git meroticket-app
```

If the repository is **private**, GitHub asks for a username and password: use your GitHub username and a
**personal access token** (GitHub → Settings → Developer settings → Personal access tokens → fine-grained,
read access to this repo) as the password.

## 4. Move the live data in

```bash
cp ~/meroticket/MeroTicket/db.sqlite3 ~/meroticket-app/db.sqlite3
cp -a ~/meroticket/MeroTicket/media ~/meroticket-app/media
```

Your **live** database and uploads are used. The local test database on your PC is **not** uploaded.

## 5. Upload the secrets (cPanel → File Manager)

1. Upload `.env.production` from your PC to `/home/merotic1/meroticket-app/`, then rename it to **`.env`**
   (File Manager → Settings → tick "Show Hidden Files" to see it).
2. Create the folder `/home/merotic1/fonepay_keys/` and upload `fonepay_private_key.pem`
   (from `C:\Users\lenovo\fonepay_keys\` on your PC) into it.
3. Lock both files down:

```bash
chmod 600 ~/meroticket-app/.env ~/fonepay_keys/fonepay_private_key.pem
chmod 700 ~/fonepay_keys
```

## 6. Install, upgrade the database, collect static files

```bash
source /home/merotic1/virtualenv/meroticket/3.11/bin/activate    # use YOUR path from step 2
cd ~/meroticket-app
pip install -r requirements.txt
python manage.py showmigrations ticket       # the live DB should show [X] 0001 and 0002 only
python manage.py migrate --plan              # lists 0003 ... 0020 to apply
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py check --deploy              # 2 warnings about HSTS / SSL redirect are OK
```

If `migrate` shows an error, **stop** and send the full output. Nothing is live yet and the old site still runs.

## 7. (Optional) Create an admin login

If you don't remember the live admin password: `python manage.py createsuperuser`

## 8. Switch the live site to the new code

```bash
cp ~/meroticket/passenger_wsgi.py ~/meroticket/passenger_wsgi.py.old
cp ~/meroticket-app/deploy/passenger_wsgi.py ~/meroticket/passenger_wsgi.py
mkdir -p ~/meroticket/tmp && touch ~/meroticket/tmp/restart.txt
```

Or click **Restart** on the Setup Python App page.

## 9. Test on the live site

1. Open https://meroticket.org. Check that the home page, an event page, `/panel/` and `/admin/` all load.
2. Make a **real small payment** with Khalti (e.g. a Rs 10 test ticket on a hidden event), check the
   ticket arrives by email, and scan it on `/scanner/`.
3. Do the same with **FonePay** (scan the QR with a bank app).
4. If a page shows "Server Error": check `~/meroticket/stderr.log` (`tail -50 ~/meroticket/stderr.log`).

## 10. Cron jobs (cPanel → Cron Jobs)

Replace `3.11` with your version from step 2:

```
*/5 * * * *  /home/merotic1/virtualenv/meroticket/3.11/bin/python /home/merotic1/meroticket-app/manage.py reconcile_payments >/dev/null 2>&1
0 * * * *    /home/merotic1/virtualenv/meroticket/3.11/bin/python /home/merotic1/meroticket-app/manage.py send_event_reminders >/dev/null 2>&1
30 3 * * *   /home/merotic1/virtualenv/meroticket/3.11/bin/python /home/merotic1/meroticket-app/manage.py cleanup_event_files --days 90 >/dev/null 2>&1
```

- `reconcile_payments` issues tickets for payments that went through but didn't come back (money deducted, no ticket).
- `send_event_reminders` emails ticket holders 24 hours before an event.
- `cleanup_event_files` deletes stored QR/receipt/design files of events settled 90+ days ago (numbers are kept).

## Rollback (if something is wrong)

```bash
cp ~/meroticket/passenger_wsgi.py.old ~/meroticket/passenger_wsgi.py
touch ~/meroticket/tmp/restart.txt
```

The old code and old database in `~/meroticket/MeroTicket/` are untouched, so the old site is back immediately.

---

## Future updates

On your PC: commit and `git push`. On the server:

```bash
bash ~/meroticket-app/deploy/cpanel_update.sh
```

It backs up `db.sqlite3` to `~/meroticket-app/backups/`, pulls from GitHub, installs packages, runs
migrations, collects static files and restarts the site.

---

# Option B: clean install (remove the old site completely)

The GitHub clone itself becomes the cPanel Python App at `/home/merotic1/meroticket-app`.
`.env.production` already uses these paths.

### B1. Save what you want to keep (do this even if you start fresh)

```bash
mkdir -p ~/old-site-backup
cp ~/meroticket/MeroTicket/db.sqlite3 ~/old-site-backup/
cp -a ~/meroticket/MeroTicket/media ~/old-site-backup/media
```

Also download `~/old-site-backup` to your PC (File Manager → Compress → Download).

### B2. Remove the old app

1. cPanel → **Setup Python App** → the old `meroticket` app → **Destroy** (trash icon).
2. Terminal:

```bash
rm -rf ~/meroticket ~/meroticket-django ~/virtualenv/meroticket
```

Do **not** touch `public_html`, `fusionitsolutions.com.np` or `panchamul`: those are your other sites.

### B3. Clone from GitHub

```bash
cd ~
git clone https://github.com/bishuu07/meroticket.git meroticket-app
cp ~/meroticket-app/deploy/passenger_wsgi.py ~/meroticket-app/passenger_wsgi.py
```

### B4. Create the Python App

cPanel → Setup Python App → **Create Application**:

| Field | Value |
|---|---|
| Python version | 3.11 or 3.12 |
| Application root | `meroticket-app` |
| Application URL | `meroticket.org` |
| Application startup file | `passenger_wsgi.py` |
| Application Entry point | `application` |

Click **Create**, then copy the `source …/bin/activate` command shown at the top.

### B5. Secrets

Upload `.env.production` to `~/meroticket-app/` and rename it to `.env`. Upload `fonepay_private_key.pem`
to `~/fonepay_keys/`. Then:

```bash
chmod 600 ~/meroticket-app/.env ~/fonepay_keys/fonepay_private_key.pem && chmod 700 ~/fonepay_keys
```

### B6. Database: choose ONE

**Keep the old data** (users, events, uploads):

```bash
cp ~/old-site-backup/db.sqlite3 ~/meroticket-app/db.sqlite3
cp -a ~/old-site-backup/media ~/meroticket-app/media
```

**Start empty**: skip this. `migrate` creates a new empty database, and you create an admin in B7.

### B7. Install and start

```bash
source /home/merotic1/virtualenv/meroticket-app/3.11/bin/activate   # YOUR command from B4
cd ~/meroticket-app
pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py createsuperuser          # needed when starting empty
python manage.py check --deploy
touch ~/meroticket-app/tmp/restart.txt
```

Then do the tests (step 9) and cron jobs (step 10) above. In the cron lines, use the virtualenv path
from B4 (`/home/merotic1/virtualenv/meroticket-app/3.11/bin/python`).

Updates later: `bash ~/meroticket-app/deploy/cpanel_update.sh`. It finds the app root and the virtualenv
by itself; if it can't, run it with `VENV=/home/merotic1/virtualenv/meroticket-app/3.11`.
