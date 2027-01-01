"""Synthetic loopback-only native BitTorrent acceptance tests.

Run with the same Python/native wheel bundled by VeloGet. No public trackers,
DHT, PEX, LSD, port mappings, personal files, or Internet downloads are used.
`run_loopback_smoke()` is also callable by packaged-app validation.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from torrent_engine import TorrentEngine, TorrentError, _component, _raw_paths

try:
    import libtorrent as lt
except ImportError:
    lt = None


def wait_for(predicate, timeout=60, description="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {description}; last value: {last!r}")


def fixture(directory):
    """Two synthetic files with deterministic content and independent pieces."""
    payloads = [b"VeloGet synthetic loopback fixture\n" * 8192, b"SKIP synthetic data\n" * 4096]
    seed = directory / "seed"
    (seed / "fixture").mkdir(parents=True)
    names = ["selected.bin", "optional.bin"]
    for name, data in zip(names, payloads):
        (seed / "fixture" / name).write_bytes(data)
    combined = b"".join(payloads)
    piece_size = 32768
    info = {b"name": b"fixture", b"piece length": piece_size,
            b"pieces": b"".join(hashlib.sha1(combined[n:n+piece_size]).digest()
                                for n in range(0, len(combined), piece_size)),
            b"files": [{b"length": len(data), b"path": [name.encode()]}
                       for name, data in zip(names, payloads)]}
    raw = lt.bencode({b"info": info})
    torrent = directory / "fixture.torrent"
    torrent.write_bytes(raw)
    return torrent, seed, payloads


def seed_session(torrent, folder):
    session = lt.session(dict(listen_interfaces="127.0.0.1:0", outgoing_interfaces="127.0.0.1",
        enable_dht=False, enable_lsd=False, enable_upnp=False, enable_natpmp=False,
        dht_bootstrap_nodes="", enable_ip_notifier=False, allow_multiple_connections_per_ip=True,
        close_redundant_connections=False, alert_mask=1))
    params = lt.add_torrent_params()
    params.ti = lt.torrent_info(str(torrent))
    params.save_path = str(folder)
    params.flags &= ~lt.torrent_flags.auto_managed
    params.flags &= ~lt.torrent_flags.paused
    params.flags |= lt.torrent_flags.disable_dht | lt.torrent_flags.disable_pex | lt.torrent_flags.disable_lsd
    handle = session.add_torrent(params)
    wait_for(lambda: handle.status().is_seeding, description="synthetic seed verification")
    wait_for(lambda: session.listen_port() > 0, description="loopback seed listener")
    return session, handle


def ready(engine, job_id):
    def check():
        view = engine.snapshot(job_id)
        if view and view["status"] == "Error":
            raise AssertionError(view["error"])
        return view if view and view["files"] else None
    return wait_for(check, description="offline torrent import")


def run_loopback_smoke(directory=None):
    """Return measured loopback results; raise on any acceptance failure."""
    if lt is None:
        raise RuntimeError("Native libtorrent is unavailable")
    temporary = tempfile.TemporaryDirectory(prefix="veloget-torrent-smoke-", dir=directory)
    engine = None
    session = None
    try:
        root = Path(temporary.name)
        torrent, seed, payloads = fixture(root)
        session, seed_handle = seed_session(torrent, seed)
        engine = TorrentEngine(root / "state", loopback_only=True)
        job = engine.add_torrent(torrent, root / "downloads")
        view = ready(engine, job)
        assert view["status"] == "Pending" and not view["approved"]
        assert engine.listen_port == 0
        engine.configure(job, sequential=True, download_limit=2 * 1024 * 1024, upload_limit=65536).result(30)
        started = time.monotonic()
        engine._last_detail[job] = float("inf")
        engine.start(job, [4, 0]).result(30)
        engine.connect_peer(job, "127.0.0.1", session.listen_port()).result(30)
        def completed():
            view = engine.snapshot(job)
            if view["status"] == "Error":
                raise AssertionError(view["error"])
            return view if view["status"] == "Completed" else None
        view = wait_for(completed, timeout=90, description="selected file transfer")
        elapsed = time.monotonic() - started
        assert view["files"][0]["progress"] == 1.0
        destination = Path(view["save_path"])
        assert (destination / "fixture" / "selected.bin").read_bytes() == payloads[0]
        assert not (destination / "fixture" / "optional.bin").exists()
        assert engine._handles[job].status().paused
        if os.name == "nt":
            assert "ZoneId=3" in Path(str(destination / "fixture" / "selected.bin") + ":Zone.Identifier").read_text()
        engine.recheck(job).result(30)
        wait_for(lambda: engine.snapshot(job)["status"] == "Paused", description="recheck returning paused")
        assert engine._handles[job].status().paused
        engine.resume(job).result(30)
        wait_for(completed, timeout=90, description="verified completed file resume")
        engine.close()
        engine = TorrentEngine(root / "state", loopback_only=True)
        engine.load().result(30)
        recovered = engine.snapshot(job)
        assert recovered["status"] == "Completed"
        assert engine.listen_port == 0
        assert engine._handles[job].status().paused
        assert recovered["files"][1]["priority"] == 0
        engine.remove(job).result(30)
        assert destination.is_dir(), "Keep-files removal deleted data"
        magnet = lt.make_magnet_uri(seed_handle.torrent_file())
        magnet_job = engine.add_magnet(magnet, root / "magnet-downloads")
        wait_for(lambda: engine.snapshot(magnet_job)["save_path"], description="offline magnet import")
        assert engine.snapshot(magnet_job)["status"] == "Pending"
        engine.fetch_metadata(magnet_job).result(30)
        engine.connect_peer(magnet_job, "127.0.0.1", session.listen_port()).result(30)
        metadata = ready(engine, magnet_job)
        assert metadata["status"] == "Awaiting selection"
        assert metadata["downloaded"] == 0
        assert engine._handles[magnet_job].status().paused
        assert all(path.stat().st_size == 0 for path in Path(metadata["save_path"]).rglob("*.bin"))
        engine.start(magnet_job, [4, 4]).result(30)
        try:
            engine.connect_peer(magnet_job, "127.0.0.1", session.listen_port()).result(30)
        except TorrentError:
            if engine.snapshot(magnet_job)["status"] != "Completed":
                raise
        wait_for(lambda: engine.snapshot(magnet_job)["status"] == "Completed", timeout=90, description="magnet payload transfer")
        magnet_view = engine.snapshot(magnet_job)
        for name, payload in zip(("selected.bin", "optional.bin"), payloads):
            assert (Path(magnet_view["save_path"]) / "fixture" / name).read_bytes() == payload
        engine.remove(magnet_job, delete_files=True).result(30)
        assert not Path(magnet_view["save_path"]).exists()
        return dict(native_version=lt.version, selected_bytes=len(payloads[0]),
                    seconds=round(elapsed, 3), bytes_per_second=round(len(payloads[0])/elapsed),
                    magnet_metadata=True, magnet_payload=True, recovery=True,
                    selected_files=True, keep_and_delete=True, network="loopback only")
    finally:
        if engine:
            engine.close()
        if session:
            session.pause()
            session.remove_torrent(seed_handle)
        session = None
        # libtorrent may release a Windows file handle on its disk thread.
        for attempt in range(40):
            try:
                temporary.cleanup()
                break
            except PermissionError:
                time.sleep(0.05)
        else:
            temporary.cleanup()



if __name__ == "__main__":
    print(json.dumps(run_loopback_smoke(), indent=2))
