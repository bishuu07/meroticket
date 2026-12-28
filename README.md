# MeroTicket – Event e-ticket booking platform (Django)

## Run locally
```bash
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```
Settings come from `.env` (copy `.env.example`). With no `EMAIL_HOST_USER` set, emails print to the console.

Tests: `python manage.py test ticket`

## Roles
| Role | How | Area |
|---|---|---|
| Customer | `/register/` | `/account/` – profile, bookings, wishlist, notifications |
| Organizer | apply at `/organizer/apply/`, admin approves | `/organizer/` – events, ticket types, attendees, reports, scanner |
| Gate staff | Django user with *staff status* | `/scanner/` |
| Admin | superuser | `/panel/` (statistics + approvals) and `/admin/` (full management) |

## Deploying to the server (cPanel, from GitHub)
Step-by-step guide: **[deploy/DEPLOY_CPANEL.md](deploy/DEPLOY_CPANEL.md)** (backup, clone, `.env`, migrate,
switch Passenger, cron jobs, rollback). Updates afterwards: `bash ~/meroticket-app/deploy/cpanel_update.sh`.

- Production settings go in a `.env` next to `manage.py` (template: `.env.example`, live Khalti/FonePay URLs).
  `DJANGO_DEBUG=False` and a real random `DJANGO_SECRET_KEY` are required.
- Never commit `.env`, databases or key files; `.gitignore` already excludes them.

## Payment safety ("money deducted but no ticket")
- Seats are held for 30 min while the customer pays, so they can't sell out mid-payment.
- Every unpaid order with a payment attempt is re-checked with Khalti/FonePay: when the customer
  returns, every 5 min by cron, and via **Check pending payments now** on `/panel/`.
  If the gateway says it was paid, tickets are issued and emailed automatically.
- Cases that need a human (duplicate payment, wrong amount, paid after the event ended, error while
  issuing) appear under **Payment issues** on `/panel/` and are emailed to the Site Settings email.
- Every gateway response is stored in **Admin → Payment logs** (and inline on each order).
- Customers can recover tickets at `/find-booking/` (email + phone) and re-send the email.
- Find old "paid but no ticket" orders: `python manage.py reconcile_payments --days 365 --dry-run`
  (then run without `--dry-run` to issue tickets / flag refunds).

On the server set `STATIC_ROOT` / `MEDIA_ROOT` in `.env` (see `.env.example`).

## Theming
All colours, radii and fonts are CSS variables at the top of `ticket/static/ticket/css/app.css`.
