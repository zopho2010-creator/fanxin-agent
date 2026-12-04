import asyncio
import time
import unittest
from contextlib import aclosing

from streaming import batch_job_events


class StreamingTests(unittest.TestCase):
    def test_first_fragment_is_immediate_and_adjacent_text_is_coalesced(self):
        async def exercise():
            async def source():
                for i in range(80):
                    await asyncio.sleep(0)
                    yield {'type':'delta','content':str(i)+','}
                yield {"type":"done"}
            started=time.monotonic()
            events=[]
            async for event in batch_job_events(source(),interval=0.03):
                if not events:self.assertLess(time.monotonic()-started,0.03)
                events.append(event)
            self.assertEqual(''.join(e['content'] for e in events if e['type']=='delta'),''.join(str(i)+',' for i in range(80)))
            self.assertLess(len(events),30)
            self.assertEqual(events[-1]['type'],'done')
        asyncio.run(exercise())

    def test_buffer_flushes_while_upstream_is_quiet_and_preserves_event_order(self):
        async def exercise():
            async def source():
                yield {"type":"delta","content":"A"}
                yield {"type":"delta","content":"B"}
                await asyncio.sleep(0.1)
                yield {"type":"tool.started","id":"tool"}
                yield {"type":"delta","content":"C"}
                yield {"type":"done"}
            started=time.monotonic()
            events=[]
            async for event in batch_job_events(source(),interval=0.02):
                if event.get('content')=='B':self.assertLess(time.monotonic()-started,0.08)
                events.append(event)
            self.assertEqual([e.get('content') or e['type'] for e in events],['A','B','tool.started','C','done'])
        asyncio.run(exercise())

    def test_cancelled_reader_is_reaped_before_source_closes(self):
        async def exercise():
            closed=[]
            async def source():
                try:
                    yield {"type":"delta","content":"first"}
                    await asyncio.Event().wait()
                finally:closed.append(True)
            async with aclosing(source()) as body:
                async with aclosing(batch_job_events(body)) as stream:
                    self.assertEqual((await anext(stream))['content'],'first')
                    waiting=asyncio.create_task(anext(stream))
                    await asyncio.sleep(0.01)
                    waiting.cancel()
                    await asyncio.gather(waiting,return_exceptions=True)
            self.assertEqual(closed,[True])
        asyncio.run(exercise())
