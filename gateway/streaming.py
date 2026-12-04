"""Coalesce adjacent text deltas without delaying the first fragment or replay."""
import asyncio
import time


def responses_input(history, prompt, image_urls):
    messages = []
    for message in [*(history or []), {"role": "user", "content": prompt, "images": image_urls}]:
        role = message["role"]
        text_type = "output_text" if role == "assistant" else "input_text"
        content = [{"type": text_type, "text": message["content"]}] if message["content"] else []
        content.extend({"type": "input_image", "image_url": url} for url in (message.get("images") or []))
        messages.append({"role": role, "content": content})
    return messages


async def batch_job_events(iterator, interval=0.04):
    queue = asyncio.Queue(maxsize=8)
    finished = object()
    async def read_upstream():
        try:
            async for chunk in iterator:
                await queue.put(chunk)
        except asyncio.CancelledError as error:
            if asyncio.current_task().cancelling():
                raise
            await queue.put(error)
        except Exception as error:
            await queue.put(error)
        else:
            await queue.put(finished)
    reader = asyncio.create_task(read_upstream())
    buffered = None
    last_flush = 0.0
    try:
        while True:
            timeout = max(0, last_flush + interval - time.monotonic()) if buffered else None
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=timeout) if timeout is not None else await queue.get()
            except TimeoutError:
                yield buffered
                buffered = None
                last_flush = time.monotonic()
                continue
            if chunk is finished or isinstance(chunk, (Exception, asyncio.CancelledError)):
                if buffered:
                    yield buffered
                if isinstance(chunk, (Exception, asyncio.CancelledError)):
                    raise chunk
                return
            event = chunk
            if event.get('type') == 'delta' and isinstance(event.get('content'), str):
                if len(event["content"]) > 2048:
                    if buffered:
                        yield buffered
                        buffered = None
                    for start in range(0, len(event["content"]), 2048):
                        yield {**event, "content": event["content"][start:start+2048]}
                    last_flush = time.monotonic()
                    continue
                same = buffered and {k:v for k,v in event.items() if k != 'content'} == {k:v for k,v in buffered.items() if k != 'content'}
                if buffered and not same:
                    yield buffered
                    buffered = None
                if buffered:
                    buffered['content'] += event['content']
                else:
                    buffered = dict(event)
                if time.monotonic() - last_flush >= interval or len(buffered['content']) >= 2048:
                    yield buffered
                    buffered = None
                    last_flush = time.monotonic()
            else:
                if buffered:
                    yield buffered
                    buffered = None
                    last_flush = time.monotonic()
                yield event
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
