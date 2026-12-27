"""Run from the browser root with python tests/outing_release_probe.py. No network."""
import asyncio
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def probe(root):
    os.environ.update(DATA_DIR=root, PROFILE_DIR=root + "/profile", FREE_OUTING_ENABLED="1")
    child = """import main, os, signal
trip = main.LEDGER.admit('free')
main.LEDGER.reserve_page(trip.id, 'free', 'https://paper.example.org/')
os.kill(os.getpid(), signal.SIGKILL)"""
    assert subprocess.run([sys.executable, "-c", child]).returncode == -signal.SIGKILL
    import main as m
    book = m.LEDGER
    assert book.release(book.admit("chat").id)  # no outing_end or idle wait
    ctx = NS(request_context=NS(request=NS(headers={"x-browser-entry": "free", "x-browser-outing": "a"*32})))
    m._outing = m.outing_mod.Outing("a"*32, "free", book.admit("free").id)
    book._db.execute("PRAGMA query_only=ON")
    try:
        await m.outing_end(ctx)
        raise AssertionError("false success")
    except m.ToolError:
        assert m._outing.released
    finally:
        book._db.execute("PRAGMA query_only=OFF")
    await m.outing_end(ctx)
    chat = book.admit("chat")
    await m.outing_end(ctx)
    assert book.admit("chat").id == chat.id and book.release(chat.id)
    m._outing = m.outing_mod.Outing("b"*32, "free", book.admit("free").id)
    await m.outing_end(ctx)
    assert book.admit("free").id == m._outing.trip_id
    print("PASS restart, write error, same token retry, chat and newer trip")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(probe(root))
