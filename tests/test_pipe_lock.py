"""Concurrency regression tests for the shared git batch pipe.

Measured 2026-12-13 (otterwiki wiki container, goal #359 lineage): concurrent
list calls inside one gunicorn worker process deadlocked GitPython's shared
`git cat-file --batch` pipe — a py-spy dump of the live hang showed a handler
thread blocked in Git.__get_object_header while the batch peer process idled
at 0% CPU. routes.py now serializes every storage.metadata call behind
_PIPE_LOCK. These tests prove the serialization directly: with a slow
metadata wrapper, no two metadata calls may ever overlap, and concurrent
readers still get correct responses.
"""

import os
import threading
import time

import pytest

from otterwiki_api import _state

API_KEY = "test-api-key-xyz"
AUTH_HEADERS = {"Authorization": f"Bearer {API_KEY}"}


@pytest.fixture(autouse=True)
def set_api_key():
    os.environ["OTTERWIKI_API_KEY"] = API_KEY
    yield
    os.environ.pop("OTTERWIKI_API_KEY", None)


def _seed(client, n=3):
    for i in range(n):
        r = client.put(
            f"/api/v1/pages/locktest/p{i}",
            json={"content": f"# Locktest {i}\n\nbody {i}"},
            headers=AUTH_HEADERS,
        )
        assert r.status_code == 201, r.get_json()


def test_metadata_reads_never_overlap(create_app):
    """Two list readers + one page reader: metadata calls must serialize."""
    client = create_app.test_client()
    _seed(client)

    storage = _state["storage"]
    original = storage.metadata
    active = [0]
    overlap = []
    guard = threading.Lock()

    def slow_metadata(filename, revision=None):
        with guard:
            active[0] += 1
            if active[0] > 1:
                overlap.append((filename, revision, active[0]))
        time.sleep(0.05)
        with guard:
            active[0] -= 1
        return original(filename, revision=revision)

    storage.metadata = slow_metadata
    try:
        statuses = []
        status_guard = threading.Lock()

        def read_list():
            c = create_app.test_client()
            r = c.get("/api/v1/pages?prefix=locktest/", headers=AUTH_HEADERS)
            with status_guard:
                statuses.append(r.status_code)

        def read_page():
            c = create_app.test_client()
            r = c.get("/api/v1/pages/locktest/p0", headers=AUTH_HEADERS)
            with status_guard:
                statuses.append(r.status_code)

        threads = [threading.Thread(target=read_list) for _ in range(2)]
        threads.append(threading.Thread(target=read_page))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert overlap == [], f"metadata calls overlapped: {overlap}"
        assert statuses == [200, 200, 200], statuses
    finally:
        storage.metadata = original


def test_pipe_lock_exists_and_releases():
    """Smoke: the module lock is a real, acquireable lock."""
    from otterwiki_api.routes import _PIPE_LOCK

    assert _PIPE_LOCK.acquire(blocking=False)
    _PIPE_LOCK.release()