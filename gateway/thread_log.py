"""The unified thread event log (docs/runtime-architecture.md, stage 2).

Every driver's events end up in one append-only table, `thread_events`, and every reader (the page's SSE,
reconnects, replays of a running turn) reads only from it:

  * Drivers that already run inside the Gateway (the ACP driver) append as they go.
  * Drivers whose events come from somewhere else (Chat jobs, the HAPI Hub) are pumped: while anyone is
    watching a thread, one pump per thread turns the driver's native source into log rows. One Hub poller
    per thread, however many tabs are open; observers (memory, handoffs) run once per turn.

Each row keeps the driver's native cursor (`native`), so a pump that starts again carries on where the
log stopped instead of resending or skipping, and a `turn` key, so a fresh page can replay the turn that
is still running (its message is not stored anywhere else yet). Event ids sent to the browser are
"L<row id>"; anything else in Last-Event-ID (an older page's cursor) starts a fresh subscription.
"""
import asyncio
import contextlib
import json
import logging
import re
import time

log = logging.getLogger("fanxin.thread_log")

SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    turn TEXT,
    native TEXT,
    kind TEXT,
    event TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_events ON thread_events(thread_id, id);
CREATE INDEX IF NOT EXISTS idx_thread_events_age ON thread_events(created_at);
"""
RETENTION_SECONDS = 7 * 86400   # the log is a mirror for streaming and reconnects, not the history
MAX_PER_THREAD = 5000
PUMP_GRACE = 30                 # seconds a pump keeps running after its last watcher left
EVENT_ID = re.compile(r"L(\d{1,18})")


class EventLog:
    def __init__(self, db):
        self.db = db
        self.listeners = {}    # thread id -> set of asyncio.Event
        with db() as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------ writing

    def append_rows(self, tid, items):
        """items: [(event dict, native cursor or None, turn key or None)] -> last row id."""
        stamp = int(time.time())
        last = None
        with self.db() as conn:
            for event, native, turn in items:
                cur = conn.execute("INSERT INTO thread_events(thread_id,turn,native,kind,event,created_at) VALUES(?,?,?,?,?,?)",
                                   (tid, turn, native, str(event.get("type") or ""), json.dumps(event, ensure_ascii=False), stamp))
                last = cur.lastrowid
        return last

    async def add(self, tid, items):
        if not items:
            return None
        last = await asyncio.to_thread(self.append_rows, tid, items)
        self.wake(tid)
        return last

    def wake(self, tid):
        for signal in list(self.listeners.get(tid, ())):
            signal.set()

    # ------------------------------------------------------------ reading

    def read(self, tid, after, limit=500):
        with self.db() as conn:
            return conn.execute("SELECT id, event FROM thread_events WHERE thread_id=? AND id>? ORDER BY id LIMIT ?",
                                (tid, after, limit)).fetchall()

    def tail(self, tid):
        with self.db() as conn:
            row = conn.execute("SELECT MAX(id) FROM thread_events WHERE thread_id=?", (tid,)).fetchone()
        return row[0] or 0

    def owns(self, tid, row_id):
        with self.db() as conn:
            return conn.execute("SELECT 1 FROM thread_events WHERE id=? AND thread_id=?", (row_id, tid)).fetchone() is not None

    def turn_start(self, tid, turn):
        """The row just before the first event of `turn`, or None when the log has nothing of it yet."""
        with self.db() as conn:
            row = conn.execute("SELECT MIN(id) FROM thread_events WHERE thread_id=? AND turn=?", (tid, turn)).fetchone()
        return row[0] - 1 if row and row[0] else None

    def native(self, tid):
        with self.db() as conn:
            row = conn.execute("SELECT native FROM thread_events WHERE thread_id=? AND native IS NOT NULL ORDER BY id DESC LIMIT 1",
                               (tid,)).fetchone()
        return row[0] if row else None

    def last_state(self, tid):
        with self.db() as conn:
            row = conn.execute("SELECT event FROM thread_events WHERE thread_id=? AND kind='thread.state' ORDER BY id DESC LIMIT 1",
                               (tid,)).fetchone()
        return json.loads(row[0]) if row else None

    def prune(self):
        cutoff = int(time.time()) - RETENTION_SECONDS
        with self.db() as conn:
            conn.execute("DELETE FROM thread_events WHERE created_at<?", (cutoff,))
            for row in conn.execute("SELECT thread_id, COUNT(*) AS n FROM thread_events GROUP BY thread_id HAVING n>?",
                                    (MAX_PER_THREAD,)).fetchall():
                conn.execute("""DELETE FROM thread_events WHERE thread_id=? AND id <= (SELECT id FROM thread_events
                    WHERE thread_id=? ORDER BY id DESC LIMIT 1 OFFSET ?)""", (row["thread_id"], row["thread_id"], MAX_PER_THREAD))

    async def wait(self, tid, timeout):
        signal = asyncio.Event()
        self.listeners.setdefault(tid, set()).add(signal)
        try:
            await asyncio.wait_for(signal.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            listeners = self.listeners.get(tid)
            if listeners is not None:
                listeners.discard(signal)
                if not listeners:
                    self.listeners.pop(tid, None)

    # ------------------------------------------------------------ the browser's stream

    def start_after(self, tid, header):
        """The log row a subscription continues after, if Last-Event-ID names one of this thread's rows."""
        match = EVENT_ID.fullmatch(header or "")
        if match and self.owns(tid, int(match[1])):
            return int(match[1])
        return None

    async def stream(self, tid, request, after, initial=()):
        yield "retry: 3000\n\n"
        for event in initial:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        quiet = 0
        while not await request.is_disconnected():
            rows = await asyncio.to_thread(self.read, tid, after)
            for row in rows:
                after = row["id"]
                yield f"id: L{row['id']}\ndata: {row['event']}\n\n"
            if rows:
                quiet = 0
                continue
            if await self.wait(tid, 2):
                await asyncio.sleep(0.05)   # let a burst of rows land before reading them together
            else:
                quiet += 2
                if quiet >= 15:
                    quiet = 0
                    yield ": keepalive\n\n"


class Pumps:
    """One pump per watched thread: the driver's native source into the log."""

    def __init__(self, event_log):
        self.log = event_log
        self.running = {}     # thread id -> {"task", "watchers", "stopper"}

    def acquire(self, tid, start):
        """`start()` returns the coroutine that pumps; it runs once however many watchers there are."""
        entry = self.running.get(tid)
        if entry is None or entry["task"].done():
            entry = {"task": asyncio.create_task(self._run(tid, start)), "watchers": 0, "stopper": None}
            self.running[tid] = entry
        if entry["stopper"] is not None:
            entry["stopper"].cancel()
            entry["stopper"] = None
        entry["watchers"] += 1

    def release(self, tid):
        entry = self.running.get(tid)
        if entry is None:
            return
        entry["watchers"] = max(0, entry["watchers"] - 1)
        if entry["watchers"] == 0 and entry["stopper"] is None:
            entry["stopper"] = asyncio.create_task(self._stop_later(tid, entry))

    async def _stop_later(self, tid, entry):
        await asyncio.sleep(PUMP_GRACE)
        if self.running.get(tid) is entry and entry["watchers"] == 0:
            entry["task"].cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await entry["task"]
            self.running.pop(tid, None)

    async def _run(self, tid, start):
        delay = 1
        while True:
            try:
                async for event, native, turn in start():
                    await self.log.add(tid, [(event, native, turn)])
                    delay = 1
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Pump for %s failed; restarting", tid)
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    async def shutdown(self):
        for entry in list(self.running.values()):
            entry["task"].cancel()
            if entry["stopper"]:
                entry["stopper"].cancel()
        await asyncio.gather(*(e["task"] for e in self.running.values()), return_exceptions=True)
        self.running.clear()
