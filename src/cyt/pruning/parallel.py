"""Concurrent execution helper for pruning work units and remote bulks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TypeVar

from cyt.config import max_prune_batch_workers

T = TypeVar("T")


def _default_max_workers() -> int:
    """Worker cap from the current config (re-read per call so daemon edits apply)."""
    try:
        return max_prune_batch_workers()
    except OSError:
        return max_prune_batch_workers({})


def run_parallel[T](
    work: Mapping[str, Callable[[], T]],
    *,
    max_workers: int | None = None,
    thread_name_prefix: str = "cyt-prune",
) -> dict[str, T]:
    """Run callables concurrently; preserve keys; propagate the first exception."""
    if not work:
        return {}
    if len(work) == 1:
        key, fn = next(iter(work.items()))
        return {key: fn()}

    cap = max_workers if max_workers is not None else _default_max_workers()
    worker_count = max(1, min(cap, len(work)))
    results: dict[str, T] = {}
    errors: list[BaseException] = []

    with ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix=thread_name_prefix,
    ) as executor:
        futures = {executor.submit(fn): key for key, fn in work.items()}
        for future in as_completed(futures):
            key = futures[future]
            try:
                results[key] = future.result()
            except BaseException as exc:
                errors.append(exc)

    if errors:
        raise errors[0]
    return results
