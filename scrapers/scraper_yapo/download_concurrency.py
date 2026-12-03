"""Bounded, ordered download prefetching for Yapo detail pages."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Iterable

DEFAULT_DOWNLOAD_WORKERS = 2
MIN_DOWNLOAD_WORKERS = 1
MAX_DOWNLOAD_WORKERS = 4


def normalize_download_workers(value: Any) -> int:
    """Validate the user-configurable download concurrency limit."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("El número de trabajadores debe ser un entero entre 1 y 4.")
    if not MIN_DOWNLOAD_WORKERS <= value <= MAX_DOWNLOAD_WORKERS:
        raise ValueError("El número de trabajadores debe estar entre 1 y 4.")
    return value


def row_key(row: dict[str, Any]) -> str:
    key = str(row.get("listing_id") or row.get("url") or "").strip()
    if not key:
        raise ValueError("Cada descarga requiere listing_id o URL.")
    return key


class OrderedDownloadPrefetcher:
    """Keep at most N downloads in flight and return results in input order.

    ``refill`` is called by the consumer after the preceding listing was
    processed. That lets the next worker start while parsing/classification
    work continues, without filling an unbounded queue. ``cancel`` prevents
    queued work from starting after a portal block or user stop.
    """

    def __init__(
        self,
        rows: Iterable[dict[str, Any]],
        fetch: Callable[[dict[str, Any]], Any],
        *,
        workers: int = DEFAULT_DOWNLOAD_WORKERS,
    ) -> None:
        self.workers = normalize_download_workers(workers)
        self._rows = iter(rows)
        self._fetch = fetch
        self._executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="yapo-detail")
        self._pending: OrderedDict[str, tuple[dict[str, Any], Future[Any]]] = OrderedDict()
        self._closed = False
        self._stopped = False
        self._seen: set[str] = set()

    def _refill(self) -> None:
        if self._closed or self._stopped:
            return
        while len(self._pending) < self.workers:
            try:
                row = next(self._rows)
            except StopIteration:
                return
            key = row_key(row)
            if key in self._seen:
                raise ValueError(f"Identidad duplicada en descargas paralelas: {key}.")
            self._seen.add(key)
            self._pending[key] = (row, self._executor.submit(self._fetch, row))

    def refill(self) -> None:
        """Start only enough work to restore the configured in-flight limit."""
        self._refill()

    def get(self, key: str) -> Any:
        """Wait for and return one scheduled result, preserving input order."""
        if self._closed:
            raise RuntimeError("El prefetcher ya está cerrado.")
        if not self._pending:
            raise KeyError(key)
        first_key = next(iter(self._pending))
        if str(key) != first_key:
            raise ValueError("Las descargas deben consumirse en el orden de entrada.")
        _, future = self._pending.pop(first_key)
        return future.result()

    def cancel(self) -> None:
        """Cancel queued work and wait only for requests already in flight."""
        if self._closed:
            return
        self._stopped = True
        for _, future in self._pending.values():
            future.cancel()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._pending.clear()
        self._closed = True

    def close(self) -> None:
        if self._closed:
            return
        self._executor.shutdown(wait=True, cancel_futures=self._stopped)
        self._pending.clear()
        self._closed = True

    def __enter__(self) -> "OrderedDownloadPrefetcher":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is not None:
            self.cancel()
        else:
            self.close()

    def __del__(self) -> None:  # pragma: no cover - defensive shutdown on exceptional exits
        try:
            self.cancel()
        except Exception:
            pass
