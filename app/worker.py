"""The worker. Run it next to the API:

    python -m app.worker

Every hour it works out the coming month of payments. Every 30
seconds it sends the reminders that are due. In production there
would be several of these running at once; they share the same
sorted set, and the database check in dispatch() stops two of them
sending the same reminder.
"""
import time

from .db import connect
from .scheduler import Notifier, dispatch, get_schedule, materialise


def main():
    conn = connect()
    notifier = Notifier()
    schedule = get_schedule()
    last_run = 0
    while True:
        if time.time() - last_run > 3600:
            print(materialise(conn, schedule))
            last_run = time.time()
        out = dispatch(conn, notifier, schedule)
        if out["sent"] or out["gave_up"]:
            print(out)
        time.sleep(30)


if __name__ == "__main__":
    main()
