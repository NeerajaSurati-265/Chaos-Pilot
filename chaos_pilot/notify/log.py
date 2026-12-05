import json
import logging

from chaos_pilot.notify.base import Notification

logger = logging.getLogger(__name__)


class LogNotifier:
    """MVP notifier: one structured log line. (The pipeline adds the timeline entry.)

    No network calls. SNS or email can be added later as another Notifier.
    """

    def notify(self, notification: Notification) -> None:
        level = logging.WARNING if notification.needs_human_attention else logging.INFO
        logger.log(
            level, "incident_notification %s", json.dumps(notification.to_dict(), default=str)
        )
