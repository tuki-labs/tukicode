"""Results and interruptions of a turn."""
import asyncio


class TurnResult(str):
    """Text of a turn plus how it ended.

    status is one of: finished, stopped, cancelled, timed_out, truncated,
    stalled or limit_reached. Only "finished" means the model ended normally.
    """

    def __new__(cls, text, status="finished", tool_results=()):
        result = super().__new__(cls, text)
        result.status = status
        result.tool_results = tuple(tool_results)
        return result


class StopRequestedException(Exception):
    """The user asked to stop."""


class StreamInterrupted(Exception):
    """The connection was lost after part of a reply had already arrived."""


async def run_until(awaitable, stopped, timeout: float | None = None):
    """Await a model request, but react within 0.1 s when the user stops.

    Not for tools: cancelling a running tool would not undo its effects.
    """
    task = asyncio.ensure_future(awaitable)
    deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
    try:
        while not task.done():
            if stopped():
                raise StopRequestedException("User requested stop")
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise asyncio.TimeoutError
            await asyncio.wait({task}, timeout=0.1)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
