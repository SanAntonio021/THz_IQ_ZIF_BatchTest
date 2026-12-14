import socket

import pytest


def test_repository_conftest_blocks_socket_creation(forbid_real_instrument_connections):
    with pytest.raises(AssertionError, match="real instrument socket"):
        socket.create_connection(("192.0.2.1", 5025), timeout=0.01)
    assert len(forbid_real_instrument_connections) == 1
    forbid_real_instrument_connections.clear()
