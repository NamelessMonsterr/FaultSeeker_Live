"""Bound provider waits even if a transport ignores its socket timeout."""
import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import copy_context
from threading import BoundedSemaphore, Thread


_slots = BoundedSemaphore(8)


class ProviderBusy(TimeoutError):
    """Local admission failure, independent of the remote provider."""


@contextmanager
def _submitted(call):
    # The waiter owns admission. A detached SDK thread can finish much later
    # but must neither retain its slot nor release a later waiter's slot.
    slots = _slots
    if not slots.acquire(blocking=False):
        raise ProviderBusy("Provider workers busy")
    try:
        context = copy_context()
        future = Future()

        def invoke():
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(context.run(call))
                except BaseException as exc:
                    future.set_exception(exc)

        Thread(target=invoke, daemon=True, name="provider-io").start()
        yield future
    finally:
        slots.release()


def bounded_call(call, seconds):
    if seconds <= 0:
        raise TimeoutError("Provider deadline expired")
    with _submitted(call) as future:
        return future.result(timeout=seconds)


async def offload(call, seconds):
    if seconds <= 0:
        raise TimeoutError("Provider deadline expired")
    with _submitted(call) as future:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=seconds)
