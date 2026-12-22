"""Bound provider waits even if a transport ignores its socket timeout."""
import asyncio
from concurrent.futures import Future
from contextvars import copy_context
from threading import BoundedSemaphore, Thread


# Never queue unbounded work behind a wedged SDK or occupy the event loop's
# default executor (also used by DNS, history and shutdown).
_slots = BoundedSemaphore(8)


def _submit(call):
    if not _slots.acquire(blocking=False):
        raise TimeoutError("Provider workers busy")
    context = copy_context()
    future = Future()

    def invoke():
        try:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(context.run(call))
                except BaseException as exc:
                    future.set_exception(exc)
        finally:
            _slots.release()

    try:
        Thread(target=invoke, daemon=True, name="provider-io").start()
    except BaseException:
        _slots.release()
        raise
    return future


def bounded_call(call, seconds):
    if seconds <= 0:
        raise TimeoutError("Provider deadline expired")
    return _submit(call).result(timeout=seconds)


async def offload(call, seconds):
    return await asyncio.wait_for(asyncio.wrap_future(_submit(call)), timeout=seconds)
