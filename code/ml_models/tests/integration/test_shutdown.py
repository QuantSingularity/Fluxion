import threading
import time

import pytest
from ml_models.core.training import TrainingCancelled
from ml_models.serving.service import ModelService


def _wait_until(predicate, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class TestShutdownStopsTraining:
    def test_shutdown_cancels_running_training_and_waits(self, tmp_path):
        service = ModelService(tmp_path)
        errors = []

        def job():
            try:
                service.train(["anomaly"], "quick")
            except TrainingCancelled as exc:
                errors.append(exc)

        thread = threading.Thread(target=job, name="test-train")
        thread.start()
        assert _wait_until(lambda: service.training_state()["running"])

        assert service.shutdown(timeout=60) is True
        thread.join(timeout=5)

        assert not thread.is_alive()
        assert errors, "training should have been cancelled"
        state = service.training_state()
        assert state["running"] is False
        assert state["error"]

    def test_train_after_shutdown_is_refused(self, tmp_path):
        service = ModelService(tmp_path)
        assert service.shutdown() is True
        with pytest.raises(TrainingCancelled):
            service.train(["compliance"], "quick")
        assert service.training_state()["running"] is False

    def test_shutdown_when_idle_returns_immediately(self, tmp_path):
        service = ModelService(tmp_path)
        started = time.perf_counter()
        assert service.shutdown(timeout=5) is True
        assert time.perf_counter() - started < 1.0
