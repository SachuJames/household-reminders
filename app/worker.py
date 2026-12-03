"""Worker entry point: materialise on a slow loop, dispatch on a fast one.

Run it next to the API:

    python -m app.worker

In production this is a fleet of stateless workers behind the Redis
sorted set, not one process. See SUBMISSION.md for how that scales.
"""
import time

from .db import connect
from .notifier import ConsoleNotifier
from .queue import get_schedule
from .scheduler import dispatch_due, materialize


def main():
    conn = connect()
    notifier = ConsoleNotifier()
    schedule = get_schedule()
    last_materialize = 0
    while True:
        if time.time() - last_materialize > 3600:
            print(materialize(conn, schedule=schedule))
            last_materialize = time.time()
        out = dispatch_due(conn, notifier, schedule=schedule)
        if out["sent"] or out["dlq"]:
            print(out, "sent so far:", len(notifier.sent))
        time.sleep(30)


if __name__ == "__main__":
    main()
