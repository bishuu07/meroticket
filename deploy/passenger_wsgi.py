"""cPanel (Passenger) entry point.

Copy this file to the Python app's root folder (/home/merotic1/meroticket/passenger_wsgi.py).
It loads the project cloned from GitHub at APP_DIR, whose .env holds the production settings.
"""
import os
import sys

APP_DIR = os.environ.get("MEROTICKET_APP_DIR", "/home/merotic1/meroticket-app")

sys.path.insert(0, APP_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "MeroTicket.settings")

from django.core.wsgi import get_wsgi_application  # noqa: E402

application = get_wsgi_application()
