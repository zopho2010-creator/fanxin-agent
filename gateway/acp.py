"""Agent Client Protocol (JSON-RPC on stdio) for the subscription CLIs that answer Chat.

Each CLI runs as one long-lived process per provider. Every Fanxin turn opens a fresh ACP session that carries
the conversation history, so regenerate and edits behave exactly as with the other Chat providers. Tool and
file access is withheld from the agent and every permission request is refused, so it can only answer in text.
"""
import asyncio
import base64
import binascii
import json
import re
import time
from contextlib import suppress

MAX_LINE = 32 * 1024 * 1024
CHAT_INSTRUCTION = (
    "你现在是 Fanxin 里的普通聊天助手。直接用文字回答用户；不要调用任何工具，不要运行命令，"
    "不要读写文件，也不要提及这条说明。"
)


class AcpError(RuntimeError):
    def __init__(self, code, message, label="ACP"):
        super().__init__(str(message or f"{label} 请求失败"))
        self.code = code


class AcpClient:
    def __init__(self, process, label):
        self.process = process
        self.label = label
        self.next_id = 0
        self.pending = {}
        self.sessions = {}
        # session id -> async callable(params) -> ACP permission outcome. Sessions without one (Chat) are refused.
        self.permission_handlers = {}
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls, command, label):
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=MAX_LINE)
        except OSError:
            raise RuntimeError(f"服务器上的 {label} 无法启动，请联系管理员") from None
        client = cls(process, label)
        try:
            result = await client.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            }, timeout=60)
        except BaseException:
            await client.close()
            raise
        if not isinstance(result, dict):
            await client.close()
            raise RuntimeError(f"{label} 握手失败")
        client.info = result
        return client

    @property
    def alive(self):
        return self.process.returncode is None and not self.reader.done()

    def _write(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())

    async def request(self, method, params, timeout=120):
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            await self.process.stdin.drain()
            return await asyncio.wait_for(future, timeout)
        except (BrokenPipeError, ConnectionResetError):
            raise RuntimeError(f"{self.label} 进程已退出，请重试") from None
        except TimeoutError:
            raise RuntimeError(f"{self.label} 响应超时，请重试") from None
        finally:
            self.pending.pop(request_id, None)

    async def notify(self, method, params):
        with suppress(BrokenPipeError, ConnectionResetError, RuntimeError):
            self._write({"jsonrpc": "2.0", "method": method, "params": params})
            await self.process.stdin.drain()

    async def _read(self):
        try:
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                method = message.get("method")
                if method and "id" in message:
                    await self._answer(message)
                elif method == "session/update":
                    params = message.get("params") or {}
                    queue = self.sessions.get(params.get("sessionId"))
                    if queue is not None:
                        queue.put_nowait(params.get("update") or {})
                elif "id" in message:
                    future = self.pending.get(message["id"])
                    if future and not future.done():
                        if "error" in message:
                            error = message["error"] if isinstance(message["error"], dict) else {}
                            future.set_exception(AcpError(error.get("code"), error.get("message"), self.label))
                        else:
                            future.set_result(message.get("result"))
        except (asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            failure = RuntimeError(f"{self.label} 进程已退出，请重试")
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure)
            for queue in self.sessions.values():
                queue.put_nowait(None)

    async def _answer(self, message):
        params = message.get("params") or {}
        handler = self.permission_handlers.get(params.get("sessionId")) if message["method"] == "session/request_permission" else None
        if handler is not None:
            # Waiting for the user must not stop the reader: answer from a task of its own.
            asyncio.create_task(self._answer_with(message, handler))
            return
        if message["method"] == "session/request_permission":
            # Chat never authorizes tools: refusing keeps the agent to a text answer.
            options = (message.get("params") or {}).get("options") or []
            reject = next((o.get("optionId") for o in options if isinstance(o, dict)
                           and o.get("kind") in {"reject_once", "reject_always"} and o.get("optionId")), None)
            outcome = {"outcome": "selected", "optionId": reject} if reject else {"outcome": "cancelled"}
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
        else:
            reply = {"jsonrpc": "2.0", "id": message["id"],
                     "error": {"code": -32601, "message": "Fanxin 不提供该能力"}}
        with suppress(BrokenPipeError, ConnectionResetError, RuntimeError):
            self._write(reply)
            await self.process.stdin.drain()

    async def _answer_with(self, message, handler):
        try:
            outcome = await handler(message.get("params") or {})
        except Exception:
            outcome = {"outcome": "cancelled"}
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome or {"outcome": "cancelled"}}}
        with suppress(BrokenPipeError, ConnectionResetError, RuntimeError):
            self._write(reply)
            await self.process.stdin.drain()

    async def close(self):
        if self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)


class AcpPool:
    """One agent process per provider, started on demand and stopped after a quiet period."""

    def __init__(self, label, command, idle_seconds, concurrency):
        self.label = label
        self.command = command
        self.idle_seconds = idle_seconds
        self.slots = asyncio.Semaphore(concurrency)
        self.lock = asyncio.Lock()
        self.reset()

    def reset(self):
        self.client = None
        self.idle_task = None
        self.active = 0
        self.last_used = 0.0

    async def get(self):
        async with self.lock:
            if self.client is None or not self.client.alive:
                if self.client is not None:
                    await self.client.close()
                self.client = await AcpClient.start(self.command(), self.label)
            if self.idle_task is None or self.idle_task.done():
                self.idle_task = asyncio.create_task(self._idle_watch())
            return self.client

    async def _idle_watch(self):
        while True:
            await asyncio.sleep(min(30, max(1, self.idle_seconds)))
            async with self.lock:
                if self.client is None:
                    return
                if self.active == 0 and time.monotonic() - self.last_used >= self.idle_seconds:
                    client, self.client = self.client, None
                    await client.close()
                    return

    async def shutdown(self):
        async with self.lock:
            if self.client is not None:
                client, self.client = self.client, None
                await client.close()


def image_block(url):
    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=\s]+)", str(url or ""))
    if not match:
        return None
    try:
        base64.b64decode(match.group(2), validate=False)
    except (binascii.Error, ValueError):
        return None
    return {"type": "image", "mimeType": match.group(1), "data": re.sub(r"\s", "", match.group(2))}


def prompt_blocks(history, prompt, image_urls, instruction=CHAT_INSTRUCTION):
    parts = [instruction] if instruction else []
    images = []
    if history:
        lines = []
        for message in history:
            speaker = "用户" if message.get("role") == "user" else "助手"
            content = str(message.get("content") or "").strip()
            if message.get("images"):
                content = (content + "\n" if content else "") + f"（附带 {len(message['images'])} 张图片）"
                images.extend(message["images"])
            if content:
                lines.append(f"{speaker}：{content}")
        if lines:
            parts.append("以下是此前的对话记录：\n<history>\n" + "\n\n".join(lines) + "\n</history>")
    parts.append("用户的新消息：\n" + str(prompt or ""))
    blocks = [{"type": "text", "text": "\n\n".join(parts)}]
    for url in [*images, *(image_urls or [])]:
        block = image_block(url)
        if block:
            blocks.append(block)
    return blocks


def acp_usage(value):
    if not isinstance(value, dict):
        return None
    try:
        input_tokens = int(value.get("inputTokens"))
        output_tokens = int(value.get("outputTokens"))
    except (TypeError, ValueError):
        return None
    total = value.get("totalTokens")
    try:
        total = int(total)
    except (TypeError, ValueError):
        total = input_tokens + output_tokens
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": total}


async def prompt_turn(client, session_id, blocks, timeout):
    """Run one prompt; yields ("text", chunk) as the agent writes and finally ("result", result)."""
    queue = asyncio.Queue()
    client.sessions[session_id] = queue
    prompt = asyncio.ensure_future(client.request("session/prompt", {"sessionId": session_id, "prompt": blocks}, timeout=timeout))

    def text_of(update):
        if update and update.get("sessionUpdate") == "agent_message_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str) and text:
                return text
        return None

    try:
        while True:
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait({getter, prompt}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in done:
                getter.cancel()
                break
            update = getter.result()
            if update is None:
                break
            text = text_of(update)
            if text:
                yield "text", text
        result = await prompt
        while not queue.empty():
            text = text_of(queue.get_nowait())
            if text:
                yield "text", text
        yield "result", result
    finally:
        if not prompt.done():
            prompt.cancel()
            await client.notify("session/cancel", {"sessionId": session_id})
            await asyncio.gather(prompt, return_exceptions=True)
        client.sessions.pop(session_id, None)


async def prompt_updates(client, session_id, blocks, timeout):
    """Run one prompt; yields ("update", session update) for everything the agent reports (text, thoughts,
    tool calls, plans) and finally ("result", result). Cancelling the generator cancels the prompt."""
    queue = asyncio.Queue()
    client.sessions[session_id] = queue
    prompt = asyncio.ensure_future(client.request("session/prompt", {"sessionId": session_id, "prompt": blocks}, timeout=timeout))
    try:
        while True:
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait({getter, prompt}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in done:
                getter.cancel()
                break
            update = getter.result()
            if update is None:
                break
            yield "update", update
        result = await prompt
        while not queue.empty():
            update = queue.get_nowait()
            if update:
                yield "update", update
        yield "result", result
    finally:
        if not prompt.done():
            prompt.cancel()
            await client.notify("session/cancel", {"sessionId": session_id})
            await asyncio.gather(prompt, return_exceptions=True)
        client.sessions.pop(session_id, None)
