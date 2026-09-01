import threading
import time

import pytest
import uvicorn

from mock_provider.server import create_app


@pytest.fixture()
def mock_server():
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.01)
    assert server.started, "mock server failed to start"
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/v1", app.state.mock_state
    server.should_exit = True
    thread.join(timeout=5)
