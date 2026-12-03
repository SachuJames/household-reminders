class NotifyError(Exception):
    pass


class ConsoleNotifier:
    """Stand-in for FCM/APNS + SMS fallback. Records what it sent.

    In production this is swapped for a provider client behind the same
    interface, and a failed push falls back to SMS, then to in-app inbox.
    """

    def __init__(self, fail_keys=None):
        self.sent = []
        self.fail_keys = set(fail_keys or [])

    def send(self, idempotency_key, payload):
        if idempotency_key in self.fail_keys:
            raise NotifyError("provider temporarily unavailable")
        self.sent.append({"key": idempotency_key, "payload": payload})
        return True
