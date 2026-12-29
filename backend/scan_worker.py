from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import multiprocessing
import os
import threading
from typing import Callable, Optional, Tuple


class ScanQueueFullError(Exception):
    """Raised when the scan job queue has reached its configured capacity."""


def _default_pipeline(slide_path: str, patient_name: str, scan_id: str) -> Tuple[dict, bytes]:
    from scan_lib import run_slide_pipeline

    return run_slide_pipeline(slide_path, patient_name, scan_id)


def _init_process_worker() -> None:
    """
    Limit per-process PyTorch/OpenMP thread oversubscription when running
    multiple scan worker processes in parallel.
    """
    try:
        import torch

        cpu_count = os.cpu_count() or 1
        max_workers = max(1, int(os.getenv("SCAN_MAX_WORKERS", str(min(2, cpu_count)))))
        threads_per_worker = max(1, cpu_count // max_workers)
        torch.set_num_threads(threads_per_worker)
    except Exception:
        pass


class ScanJobManager:
    """
    Manages concurrent slide scan execution using a bounded worker pool
    (ProcessPoolExecutor by default for true multi-core parallelism and
    isolated fastai/PyTorch model state, or ThreadPoolExecutor when configured).

    A lightweight semaphore bounds active compute slots while a bounded queue
    accepts additional requests without spawning unbounded OS threads.
    """

    def __init__(
        self,
        mode: str = "process",
        max_workers: Optional[int] = None,
        max_queue_size: int = 20,
        pipeline_fn: Optional[Callable[[str, str, str], Tuple[dict, bytes]]] = None,
    ):
        normalized_mode = mode.strip().lower()
        if normalized_mode not in ("process", "thread"):
            raise ValueError(f"Unsupported SCAN_EXECUTOR_MODE '{mode}'. Use 'process' or 'thread'.")

        cpu_count = os.cpu_count() or 1
        self.mode = normalized_mode
        self.max_workers = max(1, max_workers if max_workers is not None else min(2, cpu_count))
        self.max_queue_size = max(self.max_workers, max_queue_size)
        self._pipeline_fn = pipeline_fn or _default_pipeline

        self._lock = threading.Lock()
        self._worker_slots = threading.Semaphore(self.max_workers)
        self._executor = None
        self._shutdown = False
        self._active = 0
        self._queued = 0

    def _get_executor(self):
        with self._lock:
            if self._shutdown:
                raise RuntimeError("ScanJobManager has been shut down")
            if self._executor is None:
                if self.mode == "process":
                    ctx = multiprocessing.get_context("spawn")
                    self._executor = ProcessPoolExecutor(
                        max_workers=self.max_workers,
                        mp_context=ctx,
                        initializer=_init_process_worker,
                    )
                else:
                    self._executor = ThreadPoolExecutor(
                        max_workers=self.max_workers,
                        thread_name_prefix="scan-worker",
                    )
            return self._executor

    def stats(self) -> dict:
        with self._lock:
            return {
                "mode": self.mode,
                "max_workers": self.max_workers,
                "max_queue_size": self.max_queue_size,
                "active": self._active,
                "queued": self._queued,
            }

    def submit(
        self,
        scan_id: str,
        slide_path: str,
        patient_name: str,
        on_start: Optional[Callable[[str], None]] = None,
        on_complete: Optional[Callable[[str, dict, bytes], None]] = None,
        on_error: Optional[Callable[[str, Exception], None]] = None,
        on_finally: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("ScanJobManager is shutting down")
            if self._active + self._queued >= self.max_queue_size:
                raise ScanQueueFullError(
                    f"Scan queue is full ({self.max_queue_size} active/queued jobs). Please try again later."
                )
            self._queued += 1

        # A lightweight waiter thread acquires a worker slot, updates status to
        # "processing", awaits the worker pool future, and invokes callbacks.
        waiter = threading.Thread(
            target=self._run_job,
            args=(scan_id, slide_path, patient_name, on_start, on_complete, on_error, on_finally),
            daemon=True,
            name=f"scan-dispatch-{scan_id}",
        )
        waiter.start()

    def _run_job(
        self,
        scan_id: str,
        slide_path: str,
        patient_name: str,
        on_start: Optional[Callable[[str], None]],
        on_complete: Optional[Callable[[str, dict, bytes], None]],
        on_error: Optional[Callable[[str, Exception], None]],
        on_finally: Optional[Callable[[str, str], None]],
    ) -> None:
        slot_acquired = False
        moved_to_active = False
        try:
            self._worker_slots.acquire()
            slot_acquired = True

            with self._lock:
                self._queued -= 1
                if self._shutdown:
                    return
                self._active += 1
                moved_to_active = True

            if on_start:
                on_start(scan_id)

            executor = self._get_executor()
            future = executor.submit(self._pipeline_fn, slide_path, patient_name, scan_id)
            result, pdf_bytes = future.result()

            if on_complete:
                on_complete(scan_id, result, pdf_bytes)
        except Exception as exc:
            if on_error:
                on_error(scan_id, exc)
        finally:
            if moved_to_active:
                with self._lock:
                    self._active -= 1
            elif not slot_acquired:
                with self._lock:
                    self._queued = max(0, self._queued - 1)
            if slot_acquired:
                self._worker_slots.release()
            if on_finally:
                on_finally(scan_id, slide_path)

    def shutdown(self, wait: bool = False, cancel_futures: bool = True) -> None:
        with self._lock:
            self._shutdown = True
            executor = self._executor
            self._executor = None

        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)


def create_scan_manager_from_env() -> ScanJobManager:
    mode = os.getenv("SCAN_EXECUTOR_MODE", "process")
    raw_workers = os.getenv("SCAN_MAX_WORKERS")
    max_workers = int(raw_workers) if raw_workers else None
    max_queue_size = int(os.getenv("SCAN_MAX_QUEUE_SIZE", "20"))
    return ScanJobManager(
        mode=mode,
        max_workers=max_workers,
        max_queue_size=max_queue_size,
    )
