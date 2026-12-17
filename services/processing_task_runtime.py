"""Application-scoped task service and its single lecture worker."""

import os

from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker


_task_service = ProcessingTaskService()
_worker = None


def should_start_processing_task_worker(debug, environ=None):
    """Avoid starting a duplicate worker in Werkzeug's debug reloader parent."""
    if not debug:
        return True
    return (environ or os.environ).get("WERKZEUG_RUN_MAIN") == "true"


def get_processing_task_service():
    return _task_service


def start_processing_task_worker(processor):
    global _worker
    if _worker is None:
        _task_service.recover_interrupted()
        _worker = ProcessingTaskWorker(_task_service, processor)
    _worker.start()
    return _worker


def enqueue_processing_task(task_id):
    if _worker is None:
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError("后台任务 Worker 未启动", 'LECTURE_WORKER_UNAVAILABLE', 503)
    _worker.enqueue(task_id)
