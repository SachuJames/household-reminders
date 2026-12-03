from datetime import datetime, timezone

from app.db import connect
from app.notifier import ConsoleNotifier
from app.queue import MemorySchedule
from app.scheduler import dispatch_due, materialize
from tests.test_scheduler import seed


def test_sorted_set_drives_dispatch():
    conn = connect()
    seed(conn)
    sched = MemorySchedule()
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    materialize(conn, now=now, schedule=sched)
    assert len(sched.items) >= 3
    # Nothing is due on Dec 1 for a Dec 5 salary with offsets 3/1/0 at
    # 09:00 IST, the first job fires on Dec 2.
    out = dispatch_due(conn, ConsoleNotifier(), now=now, schedule=sched)
    assert out["sent"] == 0
    later = datetime(2026, 12, 6, tzinfo=timezone.utc)
    notifier = ConsoleNotifier()
    out = dispatch_due(conn, notifier, now=later, schedule=sched)
    assert out["sent"] == 3
    assert len(notifier.sent) == 3
    # The set is drained and a second pass sends nothing again.
    assert dispatch_due(conn, notifier, now=later, schedule=sched)["sent"] == 0
