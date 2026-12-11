"""WSGI entry point for the authenticated dashboard."""

import os

from django.core.wsgi import get_wsgi_application


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dashboard_auth.settings")
application = get_wsgi_application()
