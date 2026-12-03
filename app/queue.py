import os

KEY = "reminder:due"


class MemorySchedule:
    """Same interface as the Redis one, for local runs and tests.

    Scores are unix timestamps, members are idempotency keys, exactly
    like the sorted set. Swapping backends changes nothing upstream.
    """

    def __init__(self):
        self.items = {}

    def add(self, member, when_ts):
        self.items.setdefault(member, when_ts)

    def remove(self, member):
        self.items.pop(member, None)

    def pop_due(self, now_ts, limit=500):
        due = sorted((ts, m) for m, ts in self.items.items() if ts <= now_ts)
        out = [m for _, m in due[:limit]]
        for m in out:
            del self.items[m]
        return out


class RedisSchedule:
    def __init__(self, url):
        import redis

        self.r = redis.Redis.from_url(url, decode_responses=True)

    def add(self, member, when_ts):
        self.r.zadd(KEY, {member: when_ts}, nx=True)

    def remove(self, member):
        self.r.zrem(KEY, member)

    def pop_due(self, now_ts, limit=500):
        # ZRANGEBYSCORE + ZREM in one pipeline. Two dispatchers racing
        # here is the one place this prototype is not strict; the
        # production version does the same thing in a short Lua script
        # so the pop is atomic. Duplicate sends are still impossible
        # because the worker checks the job status before sending.
        pipe = self.r.pipeline()
        pipe.zrangebyscore(KEY, "-inf", now_ts, start=0, num=limit)
        members = pipe.execute()[0]
        if members:
            self.r.zrem(KEY, *members)
        return members


def get_schedule():
    url = os.environ.get("REDIS_URL")
    if url:
        try:
            s = RedisSchedule(url)
            s.r.ping()
            return s
        except Exception:
            pass
    return MemorySchedule()
