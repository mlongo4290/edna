"""Thread-safe in-memory tracker for backup job progress."""
import threading
import uuid
from datetime import datetime
from typing import Optional


class JobTracker:
    """Singleton that tracks running and recently completed backup jobs."""

    _instance: Optional['JobTracker'] = None
    _instance_lock = threading.Lock()

    def __new__(cls) -> 'JobTracker':
        with cls._instance_lock:
            if cls._instance is None:
                instance = super().__new__(cls)
                instance._jobs: dict = {}
                instance._lock = threading.Lock()
                cls._instance = instance
        return cls._instance

    def create(self, total: int = 0) -> str:
        """Create a new job and return its short ID."""
        job_id = str(uuid.uuid4())[:8]
        with self._lock:
            self._jobs[job_id] = {
                'id': job_id,
                'status': 'running',
                'current': 0,
                'total': total,
                'succeeded': 0,
                'failed': 0,
                'started_at': datetime.now().isoformat(),
                'completed_at': None,
            }
        return job_id

    def set_total(self, job_id: str, total: int) -> None:
        """Update the total device count once it is known."""
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id]['total'] = total

    def increment(self, job_id: str, success: bool = True) -> None:
        """Record one device as processed."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job['current'] += 1
                if success:
                    job['succeeded'] += 1
                else:
                    job['failed'] += 1

    def complete(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job['status'] = 'completed'
                job['completed_at'] = datetime.now().isoformat()

    def fail(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job['status'] = 'failed'
                job['completed_at'] = datetime.now().isoformat()

    def get(self, job_id: str) -> Optional[dict]:
        """Return job state with a computed percent field, or None if not found."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            result = dict(job)

        result['percent'] = (
            round(result['current'] / result['total'] * 100)
            if result['total'] > 0
            else 0
        )
        return result

    def get_latest(self) -> Optional[dict]:
        """Return the most recently created job, or None if no jobs exist."""
        with self._lock:
            if not self._jobs:
                return None
            latest = max(self._jobs.values(), key=lambda j: j['started_at'])
            result = dict(latest)

        result['percent'] = (
            round(result['current'] / result['total'] * 100)
            if result['total'] > 0
            else 0
        )
        return result
