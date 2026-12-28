"""cPanel (Passenger) entry point.

Live setup: the git clone /home/merotic1/meroticket-app IS the cPanel Python App root.
cPanel overwrites passenger_wsgi.py when the app is created or changed - put this one back with:
    cp ~/meroticket-app/deploy/passenger_wsgi.py ~/meroticket-app/passenger_wsgi.py
The settings come from APP_DIR/.env.
"""
import os
import sys

APP_DIR = os.environ.get("MEROTICKET_APP_DIR", "/home/merotic1/meroticket-app")

sys.path.insert(0, APP_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "MeroTicket.settings")

from django.core.wsgi import get_wsgi_application  # noqa: E402

application = get_wsgi_application()
