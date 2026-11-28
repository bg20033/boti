import json

import pytest
from fastapi.testclient import TestClient

from boti.config import Config
from boti.db import Store
from boti.server import create_app


@pytest.fixture(autouse=True)
def stable_host_memory(monkeypatch):
    # Admission tests use explicit low-memory samples. Other tests must not depend
    # on browser/AI processes running on the developer's computer.
    monkeypatch.setattr(
        "boti.resources.memory_sample", lambda: {"ram_percent": 40, "available_ram_gb": 8, "ram_gb": 16}
    )


@pytest.fixture
def store(tmp_path):
    value = Store(Config(tmp_path / "data"))
    value.seed()
    settings = value.settings()
    settings.min_free_gb = 0
    value.save_settings(settings)
    return value


@pytest.fixture
def client(store):
    with TestClient(create_app(store.config.root, background=False)) as value:
        yield value


@pytest.fixture
def admin_headers(store):
    token = (store.config.root / "secrets" / "admin.token").read_text()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def worker_headers(store):
    result = {}
    for index in range(1, 5):
        config = json.loads((store.config.root / "secrets" / f"worker-{index}.json").read_text())
        result[config["id"]] = {"Authorization": f"Bearer {config['token']}"}
        store.heartbeat(config["id"], ["transcribe", "analyze", "render"], {"test": True})
    return result
