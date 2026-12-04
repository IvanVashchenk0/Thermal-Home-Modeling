"""Shared bounded scheduling for commercial and residential simulations."""
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
import time


def coordinate_cases(cases, execute, max_workers, on_event, on_tick, *,
                     on_drain=None, check_stop=None, work_items=None, timings=None, after_event=None,
                     on_stopping=None):
    """Deliver worker events on the caller thread and refill before periodic work.

    A work item is (ordinal, argument). Existing callers use the ordinal for both.
    Each submitted job contributes at most one started and one terminal event.
    """
    events = Queue(maxsize=2 * max_workers)
    items = iter(work_items if work_items is not None else ((i, i) for i in range(len(cases))))
    running = {}
    exhausted = False

    def worker(index, argument, submitted):
        started = time.perf_counter()
        events.put(("started", index, started - submitted))
        try:
            result = execute(argument)
        except BaseException as exc:
            events.put(("error", index, exc))
        else:
            events.put(("finished", index, (time.perf_counter(), result)))

    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="energyplus-case")

    def refill():
        nonlocal exhausted
        while not exhausted and len(running) < max_workers:
            if check_stop is not None:
                check_stop()
            try:
                index, argument = next(items)
            except StopIteration:
                exhausted = True
                return
            running[index] = executor.submit(worker, index, argument, time.perf_counter())

    def dispatch(kind, index, payload, callback):
        if kind == "started":
            if timings is not None:
                timings["worker_submit_to_start_seconds"] += payload
            callback(kind, index, None)
        elif kind == "error":
            raise payload
        else:
            callback(kind, index, payload[1])

    try:
        refill()
        while running:
            if check_stop is not None:
                check_stop()
            try:
                kind, index, payload = events.get(timeout=0.2)
            except Empty:
                on_tick()
                continue
            dispatched = time.perf_counter()
            if kind != "started":
                running.pop(index).result()
            dispatch(kind, index, payload, on_event)
            if kind == "finished":
                can_refill = not exhausted
                refill()
                if timings is not None and can_refill and not exhausted:
                    timings["worker_completion_to_refill_seconds"] += time.perf_counter() - payload[0]
            if timings is not None:
                timings["coordinator_event_seconds"] += time.perf_counter() - dispatched
            if after_event is not None:
                after_event(kind)
    except BaseException as original:
        for future in running.values():
            future.cancel()
        if on_drain is None:
            raise
        if on_stopping is not None:
            try:
                on_stopping()
            except Exception as secondary:
                original.add_note(f"Could not report worker drain: {secondary}")
        # At most two events per outstanding job fit even while the caller
        # waits for active workers. Drain every successful record on failure too.
        executor.shutdown(wait=True, cancel_futures=True)
        while not events.empty():
            kind, index, payload = events.get_nowait()
            try:
                dispatch(kind, index, payload, on_drain)
            except BaseException as secondary:
                if secondary is not original:
                    original.add_note(f"Worker drain: {type(secondary).__name__}: {secondary}")
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
