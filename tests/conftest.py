"""Repository-wide safety guard for offline tests."""

import socket

import pytest


@pytest.fixture(autouse=True)
def forbid_real_instrument_connections(monkeypatch):
    attempts = []

    def forbidden_create_connection(*args, **kwargs):
        attempts.append((args, kwargs))
        raise AssertionError("Offline tests must never open a real instrument socket")

    monkeypatch.setattr(socket, "create_connection", forbidden_create_connection)
    yield attempts
    assert not attempts, "A test attempted to create a real instrument connection"
