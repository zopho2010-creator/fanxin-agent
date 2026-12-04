"""Messages sent while a turn is running, for drivers whose backend has no queue (stage 3).

The Hub queues on its own (HubDriver.native_queue). For every other driver the Gateway keeps the queue:
messages wait in `thread_queue` and one dispatcher per thread sends the next one as soon as the thread is
idle. "插队" (steer) puts the message first and stops the running turn, so it is sent right after.
The queue survives a Gateway restart: queued threads are picked up again at startup.
"""
import asyncio
import json
import logging
import time
import types

from fastapi import HTTPException

log = logging.getLogger("fanxin.thread_queue")

SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_queue (
    local_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    position REAL NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_queue ON thread_queue(thread_id, position);
"""
POLL = 1.0
MAX_WAIT = 2 * 60 * 60   # a turn that never ends does not keep a dispatcher forever
MAX_QUEUED = 50


def background_request(user):
    """What the drivers need from a request when the Gateway sends on the user's behalf."""
    return types.SimpleNamespace(headers={}, state=types.SimpleNamespace(user=user), query_params={})


class ThreadQueue:
    def __init__(self, bots):
        self.bots = bots
        self.db = bots.db
        self.tasks = {}   # thread id -> dispatcher task
        with self.db() as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------ rows

    def items(self, tid):
        with self.db() as conn:
            return conn.execute("SELECT local_id, body, created_at FROM thread_queue WHERE thread_id=? ORDER BY position",
                                (tid,)).fetchall()

    def add(self, user, tid, local_id, body, front=False):
        with self.db() as conn:
            count, low, high = conn.execute("SELECT COUNT(*), MIN(position), MAX(position) FROM thread_queue WHERE thread_id=?",
                                            (tid,)).fetchone()
            if count >= MAX_QUEUED:
                raise HTTPException(429, "排队的消息太多了，先等这几条处理完")
            position = ((low or 0) - 1) if front else ((high or 0) + 1)
            conn.execute("INSERT OR REPLACE INTO thread_queue(local_id,thread_id,owner_id,body,position,created_at) VALUES(?,?,?,?,?,?)",
                         (local_id, tid, user["id"], json.dumps(body, ensure_ascii=False), position, int(time.time())))

    def remove(self, tid, local_id):
        with self.db() as conn:
            return conn.execute("DELETE FROM thread_queue WHERE thread_id=? AND local_id=?", (tid, local_id)).rowcount > 0

    def to_front(self, tid, local_id):
        with self.db() as conn:
            low = conn.execute("SELECT MIN(position) FROM thread_queue WHERE thread_id=?", (tid,)).fetchone()[0] or 0
            return conn.execute("UPDATE thread_queue SET position=? WHERE thread_id=? AND local_id=?",
                                (low - 1, tid, local_id)).rowcount > 0

    def pop(self, tid):
        with self.db() as conn:
            row = conn.execute("SELECT local_id, owner_id, body FROM thread_queue WHERE thread_id=? ORDER BY position LIMIT 1",
                               (tid,)).fetchone()
            if row:
                conn.execute("DELETE FROM thread_queue WHERE local_id=?", (row["local_id"],))
        return row

    def queued_messages(self, tid):
        """Queued items as unified user messages, after the thread's own messages."""
        out = []
        for row in self.items(tid):
            body = json.loads(row["body"])
            out.append({"id": "q-" + row["local_id"], "role": "user", "created_at": row["created_at"] * 1000,
                        "parts": [{"type": "text", "text": body.get("text") or ""}], "queued": True, "local_id": row["local_id"]})
        return out

    # ------------------------------------------------------------ dispatching

    def dispatch(self, user, tid):
        task = self.tasks.get(tid)
        if task is None or task.done():
            self.tasks[tid] = asyncio.create_task(self._dispatch(user, tid))

    async def _dispatch(self, user, tid):
        try:
            started = time.monotonic()
            while True:
                if not await asyncio.to_thread(self.items, tid):
                    return
                try:
                    kind, ident, device_id, bot = self.bots.resolve(user, tid)
                except HTTPException:
                    return
                driver = self.bots.driver(kind)
                if await driver.busy(user, self.bots.ref(kind, ident, device_id)):
                    if time.monotonic() - started > MAX_WAIT:
                        return
                    await asyncio.sleep(POLL)
                    continue
                row = await asyncio.to_thread(self.pop, tid)
                if row is None:
                    return
                body = json.loads(row["body"])
                req = self.bots.message_body(body.get("text") or "")
                for key in ("image_urls", "attachments"):
                    if body.get(key):
                        setattr(req, key, body[key])
                try:
                    await driver.send(user, tid, self.bots.ref(kind, ident, device_id), bot, req, background_request(user))
                except Exception as error:   # the message is lost; say so in the conversation instead of retrying forever
                    log.warning("Queued message for %s failed: %s", tid, error)
                    detail = error.detail if isinstance(error, HTTPException) else "发送失败"
                    await self.bots.log.add(tid, [({"type": "error", "message": f"排队的消息没有发出去：{detail}"}, None, None)])
                started = time.monotonic()
                await asyncio.sleep(POLL)   # let the new turn start before checking again
        finally:
            if self.tasks.get(tid) is asyncio.current_task():
                self.tasks.pop(tid, None)

    async def resume(self):
        """After a restart: dispatch every thread that still has queued messages."""
        def pending():
            with self.db() as conn:
                return conn.execute("SELECT DISTINCT thread_id, owner_id FROM thread_queue").fetchall()
        for row in await asyncio.to_thread(pending):
            user = self.bots.user_row(row["owner_id"])
            if user is not None:
                self.dispatch(user, row["thread_id"])

    async def shutdown(self):
        for task in list(self.tasks.values()):
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.tasks.clear()
