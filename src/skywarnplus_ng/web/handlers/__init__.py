"""HTTP handler mixins composed into ``WebDashboard``."""

from .api_alerts import AlertsApiMixin
from .api_config import ConfigApiMixin
from .api_database import DatabaseApiMixin
from .api_health_logs import HealthLogsApiMixin
from .api_hosts import HostsApiMixin
from .api_metrics import MetricsApiMixin
from .api_notifications import NotificationsApiMixin
from .api_status import StatusApiMixin
from .api_tts_voices import TtsVoicesApiMixin
from .auth_handlers import AuthHandlersMixin
from .page_handlers import PageHandlersMixin
from .websocket_handlers import WebsocketHandlersMixin

__all__ = [
    "AlertsApiMixin",
    "AuthHandlersMixin",
    "ConfigApiMixin",
    "DatabaseApiMixin",
    "HealthLogsApiMixin",
    "HostsApiMixin",
    "MetricsApiMixin",
    "NotificationsApiMixin",
    "PageHandlersMixin",
    "StatusApiMixin",
    "TtsVoicesApiMixin",
    "WebsocketHandlersMixin",
]
