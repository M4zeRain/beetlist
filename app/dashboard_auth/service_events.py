"""Record dashboard API failures without capturing request details."""

import os
from pathlib import Path

from service_logs import record_service_event


def dashboard_log_directory() -> Path:
    return Path(os.environ["BEETLIST_DASHBOARD_AUTH_DB"]).parent


def record_dashboard_errors(get_response):
    def middleware(request):
        response = get_response(request)
        if (response.status_code >= 500 and request.path.startswith("/api/")
                and request.path != "/api/service-logs" and request.user.is_authenticated):
            record_service_event("dashboard_request_failed", directory=dashboard_log_directory())
        return response

    return middleware
