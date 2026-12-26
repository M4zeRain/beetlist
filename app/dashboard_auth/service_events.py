"""Record what goes wrong in the dashboard."""

import json
import logging
import os
from pathlib import Path

from django.core.exceptions import SuspiciousOperation


LOG = logging.getLogger(__name__)


def dashboard_log_directory() -> Path:
    return Path(os.environ["BEETLIST_DASHBOARD_AUTH_DB"]).parent


def error_text(response) -> str:
    try:
        return str(json.loads(response.content)["error"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return ""


class RecordErrors:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # The Logs tab asks again every few seconds, so its own failure would fill the log.
        if (response.status_code >= 500 and request.path.startswith("/api/") and not request.path.startswith("/api/service-logs")
                and request.user.is_authenticated and not getattr(request, "error_recorded", False)):
            LOG.error("%s %s failed (%s)", request.method, request.path, response.status_code, extra={"details": error_text(response)})
        return response

    def process_exception(self, request, exception):
        if isinstance(exception, SuspiciousOperation):
            # A visitor's malformed request, such as an unknown host name. Anyone could fill the log with these.
            return
        request.error_recorded = True
        LOG.error("%s %s failed", request.method, request.path, exc_info=exception)
