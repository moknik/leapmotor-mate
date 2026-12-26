"""Fork: a connection reset before it is accepted must not end the web's listening (WinError 64)."""
import asyncio
import socket
import struct
import sys
import threading
import time

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the fault is in Windows' own event loop")


def _reset_connections(port, seconds):
    end = time.time() + seconds
    while time.time() < end:
        with socket.socket() as c:
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
            try:
                c.connect(("127.0.0.1", port))
            except OSError:
                time.sleep(0.01)


def test_the_web_still_answers_after_connections_were_reset():
    import main
    before = asyncio.get_event_loop_policy()
    try:
        main._keep_listening_on_windows()
        loop = asyncio.new_event_loop()
    finally:
        asyncio.set_event_loop_policy(before)

    async def answer(reader, writer):
        writer.write(b"ok")
        writer.close()

    server = loop.run_until_complete(asyncio.start_server(answer, "127.0.0.1", 0))
    port = server.sockets[0].getsockname()[1]
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    try:
        threads = [threading.Thread(target=_reset_connections, args=(port, 2)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            assert c.recv(2) == b"ok"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
