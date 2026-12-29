import os
import sys
from pathlib import Path
import threading
import time
import unittest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scan_worker import ScanJobManager, ScanQueueFullError


# Top-level picklable worker functions for ProcessPoolExecutor tests
def _mp_sleep_pipeline(slide_path: str, patient_name: str, scan_id: str):
    started = time.time()
    time.sleep(0.35)
    ended = time.time()
    result = {
        "scan_id": scan_id,
        "patient_name": patient_name,
        "slide_path": slide_path,
        "pid": os.getpid(),
        "started": started,
        "ended": ended,
        "tumor_detected": False,
        "diagnosis": None,
        "tumor_tile_count": 0,
        "confidence_score": None,
        "thumbnail": "data:image/jpeg;base64,test",
        "message": "ok",
    }
    return result, f"PDF:{scan_id}".encode("utf-8")


def _mp_failing_or_ok_pipeline(slide_path: str, patient_name: str, scan_id: str):
    time.sleep(0.15)
    if "fail" in scan_id:
        raise RuntimeError(f"Simulated error on {scan_id}")
    return {"scan_id": scan_id, "pid": os.getpid()}, b"%PDF-ok"


class TestScanJobManager(unittest.TestCase):
    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            ScanJobManager(mode="invalid")

    def test_multiprocessing_runs_scans_in_parallel_processes(self):
        manager = ScanJobManager(
            mode="process",
            max_workers=2,
            max_queue_size=4,
            pipeline_fn=_mp_sleep_pipeline,
        )
        main_pid = os.getpid()
        results = {}
        errors = {}
        started_ids = []
        finally_ids = []
        done = threading.Event()
        lock = threading.Lock()

        def on_start(sid):
            with lock:
                started_ids.append(sid)

        def on_complete(sid, res, pdf):
            with lock:
                results[sid] = (res, pdf)

        def on_error(sid, exc):
            with lock:
                errors[sid] = exc

        def on_finally(sid, _path):
            with lock:
                finally_ids.append(sid)
                if len(finally_ids) == 2:
                    done.set()

        try:
            manager.submit("scan-1", "/tmp/a.svs", "DogA", on_start, on_complete, on_error, on_finally)
            manager.submit("scan-2", "/tmp/b.svs", "DogB", on_start, on_complete, on_error, on_finally)

            self.assertTrue(done.wait(timeout=15), "Multiprocessing scans did not finish in time")
            self.assertEqual(errors, {})
            self.assertEqual(set(results.keys()), {"scan-1", "scan-2"})
            self.assertEqual(set(started_ids), {"scan-1", "scan-2"})

            r1, pdf1 = results["scan-1"]
            r2, pdf2 = results["scan-2"]
            self.assertEqual(pdf1, b"PDF:scan-1")
            self.assertEqual(pdf2, b"PDF:scan-2")

            # Both ran in child worker processes (not the main process)
            self.assertNotEqual(r1["pid"], main_pid)
            self.assertNotEqual(r2["pid"], main_pid)
            # Executed concurrently in separate worker processes
            self.assertNotEqual(r1["pid"], r2["pid"])
            self.assertLess(max(r1["started"], r2["started"]), min(r1["ended"], r2["ended"]))

            stats = manager.stats()
            self.assertEqual(stats["active"], 0)
            self.assertEqual(stats["queued"], 0)
        finally:
            manager.shutdown(wait=True)

    def test_bounded_concurrency_and_queue_limit(self):
        active_now = 0
        peak_active = 0
        peak_lock = threading.Lock()
        release_first_batch = threading.Event()
        first_batch_entered = threading.Barrier(2)

        def controlled_pipeline(slide_path: str, patient_name: str, scan_id: str):
            nonlocal active_now, peak_active
            with peak_lock:
                active_now += 1
                peak_active = max(peak_active, active_now)
            try:
                if scan_id in ("s1", "s2"):
                    first_batch_entered.wait(timeout=5)
                    release_first_batch.wait(timeout=5)
                else:
                    time.sleep(0.05)
                return {"scan_id": scan_id}, b"%PDF"
            finally:
                with peak_lock:
                    active_now -= 1

        manager = ScanJobManager(
            mode="thread",
            max_workers=2,
            max_queue_size=4,
            pipeline_fn=controlled_pipeline,
        )
        completed = []
        done = threading.Event()
        lock = threading.Lock()

        def on_complete(sid, _res, _pdf):
            with lock:
                completed.append(sid)

        def on_finally(_sid, _path):
            with lock:
                if len(completed) == 4:
                    done.set()

        try:
            # Fill 2 active + 2 queued = 4 (queue full)
            for sid in ("s1", "s2", "s3", "s4"):
                manager.submit(sid, f"/tmp/{sid}.svs", "Pet", on_complete=on_complete, on_finally=on_finally)

            # Wait briefly until s1 and s2 are running
            time.sleep(0.1)
            stats_mid = manager.stats()
            self.assertEqual(stats_mid["active"] + stats_mid["queued"], 4)

            # 5th submission must be rejected with ScanQueueFullError
            with self.assertRaises(ScanQueueFullError):
                manager.submit("s5", "/tmp/s5.svs", "Pet")

            # Let first batch finish so queued jobs s3 and s4 run
            release_first_batch.set()
            self.assertTrue(done.wait(timeout=10), "Queued jobs did not finish in time")

            self.assertEqual(set(completed), {"s1", "s2", "s3", "s4"})
            self.assertEqual(peak_active, 2)
            self.assertEqual(manager.stats()["active"], 0)
            self.assertEqual(manager.stats()["queued"], 0)
        finally:
            release_first_batch.set()
            manager.shutdown(wait=True)

    def test_error_isolation_in_multiprocessing(self):
        manager = ScanJobManager(
            mode="process",
            max_workers=2,
            max_queue_size=4,
            pipeline_fn=_mp_failing_or_ok_pipeline,
        )
        completed = {}
        errors = {}
        finally_count = 0
        done = threading.Event()
        lock = threading.Lock()

        def on_complete(sid, res, pdf):
            with lock:
                completed[sid] = (res, pdf)

        def on_error(sid, exc):
            with lock:
                errors[sid] = str(exc)

        def on_finally(_sid, _path):
            nonlocal finally_count
            with lock:
                finally_count += 1
                if finally_count == 2:
                    done.set()

        try:
            manager.submit("scan-fail", "/tmp/bad.svs", "BadPet", on_complete=on_complete, on_error=on_error, on_finally=on_finally)
            manager.submit("scan-ok", "/tmp/good.svs", "GoodPet", on_complete=on_complete, on_error=on_error, on_finally=on_finally)

            self.assertTrue(done.wait(timeout=15), "Error isolation test timed out")
            self.assertIn("scan-fail", errors)
            self.assertIn("Simulated error", errors["scan-fail"])
            self.assertIn("scan-ok", completed)
            self.assertEqual(completed["scan-ok"][1], b"%PDF-ok")
            self.assertEqual(manager.stats()["active"], 0)
            self.assertEqual(manager.stats()["queued"], 0)
        finally:
            manager.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
