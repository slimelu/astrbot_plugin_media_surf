"""Drain a worker before releasing resources it may still use."""

import asyncio


async def finish_thread(function, *args, **kwargs):
    return await drain(asyncio.create_task(asyncio.to_thread(function, *args, **kwargs)))


async def cancel_tasks(*tasks):
    """Cancel each owned task once and allow its cleanup to finish."""
    owned = set(tasks) - {None, asyncio.current_task()}
    for task in owned:
        task.cancel()
    if owned:
        await drain(asyncio.gather(*owned, return_exceptions=True))


async def drain(job):
    """Wait for critical work even during repeated caller cancellation."""
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not job.cancelled():
            job.exception()
        raise
