# Updating the live MeroTicket site

| What you change | Where | How |
|---|---|---|
| Keys, passwords, email, domains (anything in `.env`) | **server only** | edit `~/meroticket-app/.env`, restart (Part A) |
| FonePay RSA key file | **server only** | replace `~/fonepay_keys/fonepay_private_key.pem`, restart (Part B) |
| Code, pages, features, fixes | **PC -> GitHub -> server** | push, then `deploy/cpanel_update.sh` (Part C) |

Never put keys in the code or in GitHub. Never edit code files directly on the server (the next `git pull` would fail).

Every terminal command below runs in **cPanel -> Terminal**. Start each session with:

```bash
cd ~/meroticket-app
source ~/virtualenv/meroticket-app/3.12/bin/activate
```

---

## Part A - change a key, password or setting (`.env`)

### A1. Back up the current file

```bash
cp .env ~/env-backup-$(date +%Y%m%d-%H%M).txt
chmod 600 ~/env-backup-*.txt
```

### A2. Edit it

```bash
nano .env
```

- Move with the arrow keys to the line, e.g. `KHALTI_SECRET_KEY=old...`, and replace the value after `=`.
- No spaces around `=`, no quotes needed, one setting per line.
- Save: **Ctrl+O**, then **Enter**. Exit: **Ctrl+X**.

### A3. Restart the site (the new value is only read on start)

```bash
touch ~/meroticket-app/tmp/restart.txt
curl -s -o /dev/null -w "%{http_code}\n" https://meroticket.org/      # 200 = OK
```

Cron jobs read `.env` themselves on every run; nothing to restart for them.

### A4. Check the values were picked up (shows set/empty, never the secret itself)

```bash
python manage.py shell -c "
from django.conf import settings as s
for k in ['KHALTI_SECRET_KEY','KHALTI_INITIATE_URL','FONEPAY_API_BASE','FONEPAY_MERCHANT_CODE','FONEPAY_USERNAME',
          'FONEPAY_PASSWORD','FONEPAY_TERMINAL_ID','FONEPAY_PRIVATE_KEY_FILE','EMAIL_HOST','EMAIL_HOST_USER',
          'EMAIL_HOST_PASSWORD','DEFAULT_FROM_EMAIL','GOOGLE_CLIENT_ID','ALLOWED_HOSTS','DEBUG']:
    v = getattr(s, k, '')
    secret = any(w in k for w in ('KEY','PASSWORD','SECRET')) and 'FILE' not in k
    print(f'{k:26}', '(set)' if secret and v else v if v else 'EMPTY')
"
```

### Which line to change

| You want to change | `.env` line(s) | After the change |
|---|---|---|
| Khalti live key | `KHALTI_SECRET_KEY=` | Restart, make a Rs 10 Khalti payment |
| Khalti sandbox <-> live | `KHALTI_INITIATE_URL=` / `KHALTI_VERIFY_URL=` (`https://khalti.com/...` live, `https://dev.khalti.com/...` sandbox) and the matching key | Restart, test payment |
| FonePay login | `FONEPAY_USERNAME=` `FONEPAY_PASSWORD=` | Restart, test payment |
| FonePay merchant / terminal | `FONEPAY_MERCHANT_CODE=` `FONEPAY_TERMINAL_ID=` | Restart, test payment |
| FonePay RSA key | see Part B | |
| Email (SMTP) | `EMAIL_HOST_USER=` `EMAIL_HOST_PASSWORD=` `DEFAULT_FROM_EMAIL=` and, if not Gmail, `EMAIL_HOST=` `EMAIL_PORT=` `EMAIL_USE_TLS=` | Restart, `python manage.py sendtestemail you@example.com` |
| Google sign-in | `GOOGLE_CLIENT_ID=` `GOOGLE_CLIENT_SECRET=` | Restart, try "Sign in with Google" |
| Add a domain (e.g. a new one) | add it to `DJANGO_ALLOWED_HOSTS=` and `https://...` to `DJANGO_CSRF_TRUSTED_ORIGINS=` (comma-separated) | Restart |
| Platform commission default | `DEFAULT_COMMISSION_PERCENT=` | Restart (only new sales) |
| Django secret key | `DJANGO_SECRET_KEY=` (new value: `python -c "import secrets;print(secrets.token_urlsafe(50))"`) | Restart. Everyone is logged out; reset links in old emails stop working |
| Debug mode | keep `DJANGO_DEBUG=False` on the live site, always | |

**Gmail SMTP:** `EMAIL_HOST_PASSWORD` must be a Google **App Password** (Google Account -> Security -> 2-Step Verification -> App passwords), 16 letters, no spaces. Your normal Gmail password does not work.

**Other SMTP, e.g. cPanel email `noreply@meroticket.org`:**

```
EMAIL_HOST=mail.meroticket.org
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=noreply@meroticket.org
EMAIL_HOST_PASSWORD=the-mailbox-password
DEFAULT_FROM_EMAIL=MeroTicket <noreply@meroticket.org>
```

### If the site breaks after an `.env` change

```bash
tail -30 ~/meroticket-app/stderr.log          # shows the reason
ls -t ~/env-backup-*.txt | head -1            # newest backup
cp "$(ls -t ~/env-backup-*.txt | head -1)" ~/meroticket-app/.env && chmod 600 ~/meroticket-app/.env
touch ~/meroticket-app/tmp/restart.txt
```

---

## Part B - replace the FonePay RSA key

Only when FonePay asks for a new key. If **you** make a new key pair, first send the new **public** key to
FonePay and wait for them to activate it; until then keep the old private key.

```bash
cp ~/fonepay_keys/fonepay_private_key.pem ~/fonepay_keys/fonepay_private_key.old-$(date +%Y%m%d).pem
nano ~/fonepay_keys/fonepay_private_key.pem
```

Delete everything in nano (hold **Ctrl+K** until empty), paste the new key from `-----BEGIN PRIVATE KEY-----`
to `-----END PRIVATE KEY-----`, save (**Ctrl+O**, **Enter**, **Ctrl+X**). Then:

```bash
chmod 600 ~/fonepay_keys/fonepay_private_key.pem
python manage.py shell -c "from ticket import fonepay_v2 as f; f._load_private_key(); print('FonePay key OK, signature', len(f.sign('{}')), 'chars')"
touch ~/meroticket-app/tmp/restart.txt
```

Then make a small FonePay test payment.

---

## Part C - change the code (pages, features, fixes)

### C1. On your PC

```bash
cd "C:\Users\lenovo\Desktop\MeroTicket (1)\MeroTicket"
python manage.py runserver          # check the change at http://127.0.0.1:8000
python manage.py test ticket        # all tests should say OK
git status                          # .env, db.sqlite3, media must NOT be listed
git add -A
git commit -m "Describe the change"
git push
```

### C2. On the server

```bash
bash ~/meroticket-app/deploy/cpanel_update.sh
```

That one command:

1. copies `db.sqlite3` to `~/meroticket-app/backups/` (keeps the last 20)
2. `git pull` (gets your change)
3. `pip install -r requirements.txt` (new packages, if any)
4. `python manage.py migrate` (database changes, if any)
5. `python manage.py collectstatic` (new CSS/JS/images)
6. restarts the site

### C3. Check

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://meroticket.org/
tail -20 ~/meroticket-app/stderr.log
```

Open the changed page in the browser (Ctrl+F5 to skip the cache).

### If the update broke something

Fastest - undo the last commit on the PC and deploy again:

```bash
git revert HEAD
git push
```

then on the server `bash ~/meroticket-app/deploy/cpanel_update.sh`.

If a **database** change went wrong, restore the backup made just before the update:

```bash
ls -t ~/meroticket-app/backups/ | head -3
cp ~/meroticket-app/backups/db-YYYYMMDD-HHMMSS.sqlite3 ~/meroticket-app/db.sqlite3     # the newest db-... file
touch ~/meroticket-app/tmp/restart.txt
```

### If `git pull` says "Your local changes would be overwritten"

Someone edited a file on the server. Throw those edits away (your `.env`, database and uploads are not affected):

```bash
cd ~/meroticket-app
git status
git checkout -- .
bash deploy/cpanel_update.sh
```

---

## Part D - other useful commands

| Task | Command |
|---|---|
| Restart the site | `touch ~/meroticket-app/tmp/restart.txt` |
| See errors | `tail -50 ~/meroticket-app/stderr.log` |
| Which code version is live | `cd ~/meroticket-app && git log -1 --oneline` |
| New admin user | `python manage.py createsuperuser` |
| Reset a password | `python manage.py changepassword USERNAME` |
| Send a test email | `python manage.py sendtestemail you@example.com` |
| Check payments by hand | `python manage.py reconcile_payments` |
| Download a DB backup | File Manager -> `meroticket-app/backups/` -> Download |

**If you change the Python App in cPanel** (version, recreate, "startup file"), cPanel may overwrite
`passenger_wsgi.py`. Put the project's own file back and restart:

```bash
cp ~/meroticket-app/deploy/passenger_wsgi.py ~/meroticket-app/passenger_wsgi.py
touch ~/meroticket-app/tmp/restart.txt
```

A Python version change also needs the packages installed again (`pip install -r requirements.txt` with the new
virtualenv), and the cron job paths updated to the new `virtualenv/meroticket-app/<version>/bin/python`.
