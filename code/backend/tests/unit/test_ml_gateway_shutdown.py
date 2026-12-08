import asyncio
import threading
import time

import pytest
from config.settings import settings
from services.ml import get_ml_gateway, reset_ml_gateway


@pytest.fixture
def local_bootstrap_settings(tmp_path):
    saved = (
        settings.ml.ML_MODE,
        settings.ml.ML_SERVICE_URL,
        settings.ml.ML_MODEL_PATH,
        settings.ml.ML_AUTO_BOOTSTRAP,
        settings.ml.ML_BOOTSTRAP_PROFILE,
    )
    settings.ml.ML_MODE = "local"
    settings.ml.ML_SERVICE_URL = None
    settings.ml.ML_MODEL_PATH = str(tmp_path)
    settings.ml.ML_AUTO_BOOTSTRAP = True
    settings.ml.ML_BOOTSTRAP_PROFILE = "full"
    asyncio.run(reset_ml_gateway())
    yield
    asyncio.run(reset_ml_gateway())
    (
        settings.ml.ML_MODE,
        settings.ml.ML_SERVICE_URL,
        settings.ml.ML_MODEL_PATH,
        settings.ml.ML_AUTO_BOOTSTRAP,
        settings.ml.ML_BOOTSTRAP_PROFILE,
    ) = saved


def test_shutdown_stops_background_bootstrap(local_bootstrap_settings):
    """A gateway shut down mid-bootstrap must leave no training thread behind."""

    async def scenario() -> None:
        gateway = get_ml_gateway()
        await gateway.startup()
        backend = gateway._backend
        deadline = time.time() + 60
        while time.time() < deadline:
            if backend.service.training_state()["running"]:
                break
            await asyncio.sleep(0.05)
        assert backend.service.training_state()["running"]
        await gateway.shutdown()
        assert not backend.service.training_state()["running"]

    asyncio.run(scenario())
    leftovers = [
        t.name
        for t in threading.enumerate()
        if t.name in {"ml-bootstrap", "ml-train"} and t.is_alive()
    ]
    assert leftovers == []
