"""Native, isolated BitTorrent jobs; this module never imports Qt.

UI API: construct TorrentEngine(state_directory), then poll snapshots() with a
QTimer. add_torrent(path, folder) and add_magnet(uri, folder) return a job ID
immediately. All other commands return concurrent.futures.Future; never wait on
these in the UI thread. Adding is offline. fetch_metadata(id) explicitly allows
metadata exchange only and stops at file selection. start(id, priorities=None)
explicitly allows payload transfer. File priorities are 0 (skip) through 7.
configure accepts sequential, download_limit/upload_limit (bytes/sec; 0 unlimited),
seed, ratio_limit (0 unlimited when seeding), dht and pex. Discovery and seeding
are opt-in. pause/resume/recheck/remove and close(wait=False) are asynchronous.
Recovery always loads paused, regardless of the previous transfer state.

Each job owns an exclusively created VeloGet-<uuid> directory. Downloads never
merge with existing folders. Metadata paths are validated both before and after
libtorrent parsing; links, Windows device names, ADS and case collisions fail
closed. No automatic port mapping or local discovery is enabled. loopback_only
is intended for synthetic integration tests, and disables trackers and discovery.
"""
from __future__ import annotations

import copy
from concurrent.futures import Future
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import shutil
import threading
import time
import uuid
from urllib.parse import urlsplit

from windows_files import has_link_component, mark_download


class TorrentError(ValueError):
    """A torrent cannot safely perform the requested operation."""


_DEVICE = re.compile(r"^(CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\..*)?$", re.I)
_MARKER = ".veloget-job.json"
_MAX_METADATA = 16 * 1024 * 1024
_CONFIG = dict(sequential=False, download_limit=0, upload_limit=0, seed=False,
               ratio_limit=0.0, dht=False, pex=False)


def _component(value):
    if isinstance(value, bytes):
        value = value.decode("utf-8", "strict")
    if (not isinstance(value, str) or not value or value in (".", "..")
            or value[-1:] in (" ", ".") or len(value) > 240
            or any(ord(c) < 32 or ord(c) == 127 or c in '<>:"/\\|?*' for c in value)
            or _DEVICE.fullmatch(value) or value.casefold() == _MARKER):
        raise TorrentError("Torrent contains an unsafe Windows filename")
    return value


def _raw_paths(metadata):
    """Inspect original bencoded names, before native path sanitization."""
    info = metadata.get(b"info", metadata)
    _component(info.get(b"name.utf-8", info.get(b"name", b"")))
    if b"files" in info:
        for item in info[b"files"]:
            if b"l" in item.get(b"attr", b"") or b"symlink path" in item:
                raise TorrentError("Torrent symbolic links are not supported")
            for part in item.get(b"path.utf-8", item.get(b"path", [])):
                _component(part)
    def tree(node):
        for name, child in node.items():
            if name:
                _component(name)
                tree(child)
            elif b"l" in child.get(b"attr", b"") or b"symlink path" in child:
                raise TorrentError("Torrent symbolic links are not supported")
    if b"file tree" in info:
        tree(info[b"file tree"])


def _paths(ti):
    fs = ti.files()
    if not 0 < fs.num_files() <= 100000:
        raise TorrentError("Torrent file count is unsupported")
    result, seen, directories = [], set(), set()
    for index in range(fs.num_files()):
        name = fs.file_path(index).replace("\\", "/")
        parts = name.split("/")
        for part in parts:
            _component(part)
        folded = "/".join(parts).casefold()
        ancestors = ["/".join(parts[:i]).casefold() for i in range(1, len(parts))]
        if folded in seen or folded in directories or any(parent in seen for parent in ancestors):
            raise TorrentError("Torrent has colliding file paths")
        seen.add(folded)
        directories.update(ancestors)
        # libtorrent's file_flags_t::flag_symlink is 8.
        if int(fs.file_flags(index)) & 8:
            raise TorrentError("Torrent symbolic links are not supported")
        pad = bool(int(fs.file_flags(index)) & 1)
        result.append(dict(index=index, path="/".join(parts), size=fs.file_size(index),
                           priority=0 if pad else 4, progress=0.0, pad=pad))
    if not result or len(result) > 100000:
        raise TorrentError("Torrent file count is unsupported")
    return result


def _safe_path(path):
    path = Path(path).absolute()
    if has_link_component(path):
        raise TorrentError("Torrent path contains a symbolic link or junction")
    return path


def _atomic(path, data):
    _safe_path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class TorrentEngine:
    def __init__(self, directory: Path, *, loopback_only=False):
        self.directory = Path(directory).absolute()
        self.loopback_only = bool(loopback_only)
        self._lock = threading.RLock()
        self._queue = queue.Queue()
        self._thread = None
        self._jobs = {}
        self._views = {}
        self._handles = {}
        self._hashes = {}
        self._session = None
        self._lt = None
        self._closed = False
        self._loaded = False
        self._last_save = 0.0
        self._listening = False
        self._engine_error = ""
        self._dht_enabled = False
        self._marked = {}
        self._finishing = set()
        self._flushing = set()
        self._rechecking = set()
        self._last_detail = {}

    @staticmethod
    def available():
        try:
            return importlib.util.find_spec("libtorrent") is not None
        except (ImportError, ValueError):
            return False

    @property
    def error(self):
        return self._engine_error

    def _submit(self, operation, *args, **kwargs):
        future = Future()
        with self._lock:
            if self._closed:
                future.set_exception(RuntimeError("Torrent engine is closed"))
                return future
            self._queue.put((operation, args, kwargs, future))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="VeloGet torrents", daemon=True)
                self._thread.start()
        return future

    def load(self):
        """Load recovered jobs asynchronously without authorizing network."""
        return self._submit("load")

    def _add(self, source, folder, kind):
        job_id = uuid.uuid4().hex
        view = self._blank(job_id, str(source), str(Path(folder).absolute()), kind)
        with self._lock:
            self._views[job_id] = copy.deepcopy(view)
        self._submit("add", view)
        return job_id

    def add_torrent(self, path, folder):
        return self._add(Path(path).absolute(), folder, "torrent")

    def add_magnet(self, uri, folder):
        return self._add(uri, folder, "magnet")

    def fetch_metadata(self, job_id):
        return self._submit("metadata", job_id)

    def start(self, job_id, priorities=None):
        return self._submit("start", job_id, priorities)

    start_download = start

    def pause(self, job_id):
        return self._submit("pause", job_id)

    def resume(self, job_id):
        return self._submit("resume", job_id)

    def recheck(self, job_id):
        return self._submit("recheck", job_id)

    def remove(self, job_id, delete_files=False):
        return self._submit("remove", job_id, bool(delete_files))

    def configure(self, job_id, **options):
        return self._submit("configure", job_id, options)

    def set_priorities(self, job_id, priorities):
        return self._submit("priorities", job_id, priorities)

    def connect_peer(self, job_id, host, port):
        return self._submit("peer", job_id, host, port)

    def snapshots(self, include_files=True):
        # First poll also loads recovery; construction itself stays inert.
        if not self._loaded and not self._closed:
            self.load()
        with self._lock:
            if include_files:
                return copy.deepcopy(list(self._views.values()))
            return copy.deepcopy([{k: v for k, v in view.items() if k != "files"}
                                  for view in self._views.values()])

    def snapshot(self, job_id):
        with self._lock:
            return copy.deepcopy(self._views.get(job_id))

    @property
    def listen_port(self):
        return self._session.listen_port() if self._session is not None else 0

    def close(self, wait=True):
        with self._lock:
            if not self._closed:
                if self._thread is not None:
                    self._queue.put(("close", (), {}, Future()))
                self._closed = True
            thread = self._thread
        if wait and thread and thread is not threading.current_thread():
            thread.join(timeout=8)

    @staticmethod
    def _blank(job_id, source, folder, kind):
        return dict(id=job_id, source=source, kind=kind, folder=folder, save_path="",
                    name=Path(source).name if kind == "torrent" else "Magnet link",
                    status="Pending", error="", progress=0.0, downloaded=0,
                    uploaded=0, download_rate=0, upload_rate=0, total_size=0,
                    selected_size=0, peers=0, seeds=0, trackers=[], pieces_done=0,
                    pieces_total=0, files=[], infohash="", infohashes=[],
                    config=copy.deepcopy(_CONFIG), approved=False, metadata_only=False,
                    completed=False, created=time.time(), duplicate_of="")

    def _publish(self, job, files=True):
        with self._lock:
            view = copy.deepcopy({k: v for k, v in job.items() if k != "files"})
            view["files"] = (copy.deepcopy(job["files"]) if files else
                             self._views.get(job["id"], {}).get("files", []))
            self._views[job["id"]] = view

    def _init(self):
        import libtorrent as lt
        self._lt = lt
        root = _safe_path(self.directory)
        root.mkdir(parents=True, exist_ok=True)
        self._session = lt.session(dict(enable_dht=False, enable_lsd=False,
            enable_upnp=False, enable_natpmp=False, listen_interfaces="",
            dht_bootstrap_nodes="", enable_ip_notifier=False, max_metadata_size=_MAX_METADATA,
            ssrf_mitigation=True, validate_https_trackers=True,
            outgoing_interfaces="127.0.0.1" if self.loopback_only else "",
            incoming_starts_queued_torrents=False, ignore_limits_on_local_network=False,
            allow_multiple_connections_per_ip=self.loopback_only,
            close_redundant_connections=not self.loopback_only,
            alert_mask=int(lt.alert.category_t.error_notification |
                           lt.alert.category_t.storage_notification |
                           lt.alert.category_t.status_notification |
                           lt.alert.category_t.tracker_notification)))
        if self.loopback_only:
            address_filter = lt.ip_filter()
            address_filter.add_rule("0.0.0.0", "255.255.255.255", 1)
            address_filter.add_rule("127.0.0.0", "127.255.255.255", 0)
            address_filter.add_rule("::", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 1)
            address_filter.add_rule("::1", "::1", 0)
            self._session.set_ip_filter(address_filter)
        state = self.directory / "torrents.json"
        if state.exists():
            _safe_path(state)
            if state.stat().st_size > 32 * 1024 * 1024:
                raise TorrentError("Torrent recovery state is too large")
            records = json.loads(state.read_text("utf-8"))
            if records.get("version") != 1:
                raise TorrentError("Unsupported torrent recovery state")
            for job in records.get("jobs", []):
                try:
                    self._recover(job)
                except Exception as exc:
                    if isinstance(job, dict) and re.fullmatch(r"[a-f0-9]{32}", str(job.get("id", ""))):
                        job["status"], job["error"] = "Error", str(exc)
                        self._jobs[job["id"]] = job
                        self._publish(job)
        self._loaded = True

    def _run(self):
        try:
            self._init()
        except Exception as exc:
            self._engine_error = str(exc)
            self._loaded = True
        running = True
        while running:
            try:
                operation, args, kwargs, future = self._queue.get(timeout=0.15)
            except queue.Empty:
                operation = None
            if operation:
                try:
                    if operation == "close":
                        self._shutdown()
                        running = False
                        result = None
                    elif self._engine_error:
                        if operation == "add":
                            job = args[0]
                            job["status"], job["error"] = "Error", self._engine_error
                            self._publish(job)
                        raise TorrentError(self._engine_error)
                    else:
                        result = self._command(operation, *args, **kwargs)
                    future.set_result(result)
                except Exception as exc:
                    key = args[0].get("id") if args and isinstance(args[0], dict) else args[0] if args else None
                    job = self._jobs.get(key)
                    if job:
                        job["error"] = str(exc)
                        if operation in ("add", "start", "resume", "metadata", "priorities"):
                            job["status"] = "Error"
                            if key in self._handles:
                                self._handles[key].pause()
                        self._publish(job)
                    future.set_exception(exc)
            if self._session is not None and running:
                try:
                    self._alerts()
                    self._tick()
                    if time.monotonic() - self._last_save > 10:
                        self._save()
                except Exception as exc:
                    self._engine_error = str(exc)
                    for handle in self._handles.values():
                        handle.pause()
        self._handles.clear()
        self._session = None

    def _hash_keys(self, hashes):
        result = []
        if hashes.has_v1():
            result.append("v1:" + str(hashes.v1))
        if hashes.has_v2():
            result.append("v2:" + str(hashes.v2))
        if not result:
            raise TorrentError("Torrent has no supported infohash")
        return result

    def _register(self, job, hashes):
        keys = self._hash_keys(hashes)
        for key in keys:
            duplicate = self._hashes.get(key)
            if duplicate and duplicate != job["id"]:
                job["duplicate_of"] = duplicate
                raise TorrentError("This torrent is already in the queue")
        for key in keys:
            self._hashes[key] = job["id"]
        job["infohashes"] = keys
        job["infohash"] = keys[0].split(":", 1)[1]

    def _torrent(self, raw):
        if len(raw) > _MAX_METADATA:
            raise TorrentError("Torrent metadata exceeds 16 MiB")
        decoded = self._lt.bdecode(raw)
        _raw_paths(decoded)
        ti = self._lt.torrent_info(decoded)
        _paths(ti)
        return ti

    def _guard(self, job):
        root = _safe_path(job["save_path"])
        folder = _safe_path(job["folder"])
        if root.parent != folder or root.name != "VeloGet-" + job["id"]:
            raise TorrentError("Torrent directory ownership is invalid")
        marker = root / _MARKER
        _safe_path(marker)
        if json.loads(marker.read_text("utf-8")).get("id") != job["id"]:
            raise TorrentError("Torrent directory ownership marker is invalid")
        for parent, directories, files in os.walk(root, followlinks=False):
            for name in directories + files:
                item = _safe_path(Path(parent) / name)
                if item.is_file() and item.stat().st_nlink > 1:
                    raise TorrentError("Torrent directory contains a hard link")
        return root

    def _delete_tree(self, job):
        # Keep ownership evidence until every native payload handle is released.
        # A partially failed rmtree can remove that marker before hitting a busy
        # payload, making safe retry impossible.
        root = self._guard(job)
        for parent, directories, files in os.walk(root, topdown=False, followlinks=False):
            for name in files:
                path = _safe_path(Path(parent) / name)
                if path != root / _MARKER:
                    path.unlink()
            for name in directories:
                _safe_path(Path(parent) / name).rmdir()
        marker = root / _MARKER
        marker.unlink()
        try:
            root.rmdir()
        except OSError:
            if root.is_dir():
                _atomic(marker, json.dumps({"id": job["id"]}).encode())
            raise

    def _make_handle(self, job, params):
        lt = self._lt
        params.save_path = job["save_path"]
        params.flags |= lt.torrent_flags.paused | lt.torrent_flags.disable_dht | lt.torrent_flags.disable_lsd | lt.torrent_flags.disable_pex
        params.flags &= ~lt.torrent_flags.auto_managed
        params.flags &= ~lt.torrent_flags.seed_mode
        params.flags &= ~lt.torrent_flags.no_verify_files
        params.flags |= lt.torrent_flags.duplicate_is_error
        # Metadata acquisition must not request a single payload block.
        if not params.ti:
            params.flags |= lt.torrent_flags.upload_mode | lt.torrent_flags.default_dont_download
        elif not job["approved"]:
            params.flags |= lt.torrent_flags.upload_mode
            params.file_priorities = [0] * params.ti.num_files()
        if self.loopback_only:
            params.flags |= lt.torrent_flags.override_trackers | lt.torrent_flags.override_web_seeds
            params.trackers = []
            params.url_seeds = []
            params.http_seeds = []
            params.peers = []
            params.dht_nodes = []
        self._handles[job["id"]] = self._session.add_torrent(params)
        self._apply_config(job)

    def _recover(self, job):
        if not re.fullmatch(r"[a-f0-9]{32}", str(job.get("id", ""))):
            raise TorrentError("Invalid torrent recovery identifier")
        self._jobs[job["id"]] = job
        self._guard(job)
        metadata = self.directory / (job["id"] + ".torrent")
        resume = self.directory / (job["id"] + ".resume")
        params = self._lt.add_torrent_params()
        if resume.exists():
            _safe_path(resume)
            if resume.stat().st_size <= 32 * 1024 * 1024:
                params = self._lt.read_resume_data(resume.read_bytes())
        # Resume files may not override filenames, peers, storage location or metadata.
        params.renamed_files = {}
        params.peers = []
        params.banned_peers = []
        if metadata.exists():
            _safe_path(metadata)
            params.ti = self._torrent(metadata.read_bytes())
        elif job.get("kind") == "magnet":
            params = self._lt.parse_magnet_uri(job["source"])
        else:
            raise TorrentError("Recovery metadata is missing")
        hashes = params.ti.info_hashes() if params.ti else params.info_hashes
        self._register(job, hashes)
        job["config"] = dict(_CONFIG, **{k: v for k, v in job.get("config", {}).items() if k in _CONFIG})
        job["metadata_only"] = False
        job["error"] = ""
        job["status"] = "Completed" if job.get("completed") else "Paused"
        self._make_handle(job, params)
        if params.ti:
            previous = job.get("files", [])
            job["files"] = _paths(params.ti)
            priorities = [f.get("priority", 4) for f in previous]
            if len(priorities) == len(job["files"]):
                self._priorities(job, priorities)
        self._publish(job)

    def _metadata_ready(self, job, ti):
        # Re-validate the original info dictionary received over the wire.
        _raw_paths(self._lt.bdecode(bytes(ti.metadata())))
        files = _paths(ti)
        self._register(job, ti.info_hashes())
        job.update(name=ti.name(), files=files, total_size=ti.total_size(),
                   selected_size=sum(f["size"] for f in files if f["priority"]),
                   pieces_total=ti.num_pieces(), private=bool(ti.priv()))
        raw = self._lt.bencode(self._lt.create_torrent(ti).generate())
        _atomic(self.directory / (job["id"] + ".torrent"), raw)

    def _command(self, operation, *args):
        if operation == "load":
            return True
        if operation == "add":
            job = args[0]
            self._jobs[job["id"]] = job
            params = self._lt.add_torrent_params()
            if job["kind"] == "torrent":
                source = _safe_path(job["source"])
                if source.stat().st_size > _MAX_METADATA:
                    raise TorrentError("Torrent metadata exceeds 16 MiB")
                params.ti = self._torrent(source.read_bytes())
                self._register(job, params.ti.info_hashes())
            else:
                source = job["source"]
                if not isinstance(source, str) or len(source) > 65536 or urlsplit(source).scheme.lower() != "magnet":
                    raise TorrentError("Invalid magnet link")
                params = self._lt.parse_magnet_uri(source)
                self._register(job, params.info_hashes)
            folder = _safe_path(job["folder"])
            folder.mkdir(parents=True, exist_ok=True)
            root = folder / ("VeloGet-" + job["id"])
            root.mkdir(exist_ok=False)
            job["save_path"] = str(root)
            _atomic(root / _MARKER, json.dumps({"id": job["id"]}).encode())
            if params.ti:
                self._metadata_ready(job, params.ti)
            elif params.name:
                job["name"] = params.name
            self._make_handle(job, params)
            self._publish(job)
            self._save()
            return job["id"]
        job_id = args[0]
        if job_id not in self._jobs:
            raise KeyError("Unknown torrent job")
        job = self._jobs[job_id]
        handle = self._handles.get(job_id)
        if operation == "remove":
            self._finishing.discard(job_id)
            self._rechecking.discard(job_id)
            delete = args[1]
            if delete and job.get("save_path"):
                self._guard(job)
            if handle:
                handle.pause()
                self._session.remove_torrent(handle)
                del self._handles[job_id]
                self._flushing.discard(job_id)
                # Close native file handles before removing only our private tree.
                if delete:
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        self._alerts()
                        try:
                            self._delete_tree(job)
                            break
                        except PermissionError:
                            time.sleep(0.05)
                    else:
                        raise TorrentError("Torrent files are still busy; retry removal")
            elif delete and job.get("save_path"):
                self._delete_tree(job)
            for key in job.get("infohashes", []):
                if self._hashes.get(key) == job_id:
                    del self._hashes[key]
            for suffix in (".torrent", ".resume"):
                target = self.directory / (job_id + suffix)
                _safe_path(target).unlink(missing_ok=True)
            del self._jobs[job_id]
            with self._lock:
                self._views.pop(job_id, None)
            self._save()
            return True
        if not handle:
            raise TorrentError(job.get("error") or "Torrent is unavailable")
        if operation == "configure":
            options = args[1]
            if set(options) - set(_CONFIG):
                raise TorrentError("Unknown torrent setting")
            for key, value in options.items():
                if key in ("download_limit", "upload_limit"):
                    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2147483647:
                        raise TorrentError("Transfer limits must be nonnegative bytes per second")
                elif key == "ratio_limit":
                    if not isinstance(value, (int, float)) or not 0 <= value <= 1000000:
                        raise TorrentError("Invalid seeding ratio")
                elif not isinstance(value, bool):
                    raise TorrentError("Torrent toggles must be boolean")
            if self.loopback_only and any(options.get(k) for k in ("dht", "pex")):
                raise TorrentError("Public discovery is disabled in loopback mode")
            job["config"].update(options)
            self._apply_config(job)
        elif operation == "pause":
            self._finishing.discard(job_id)
            self._rechecking.discard(job_id)
            handle.pause()
            job["status"] = "Paused"
        elif operation == "metadata":
            if handle.has_metadata():
                return True
            self._guard(job)
            job.update(approved=True, metadata_only=True, status="Metadata", error="")
            self._network()
            self._apply_config(job)
            handle.set_flags(self._lt.torrent_flags.upload_mode)
            handle.resume()
        elif operation in ("start", "resume"):
            self._finishing.discard(job_id)
            self._rechecking.discard(job_id)
            self._guard(job)
            if not handle.has_metadata():
                raise TorrentError("Fetch magnet metadata and choose files first")
            priorities = args[1] if operation == "start" and len(args) > 1 else None
            if priorities is not None:
                self._priorities(job, priorities)
            elif job["files"]:
                self._priorities(job, [f["priority"] for f in job["files"]])
            if not job["selected_size"]:
                raise TorrentError("Select at least one nonempty file")
            self._prepare(job)
            job.update(approved=True, metadata_only=False, status="Downloading", error="")
            self._network()
            self._apply_config(job)
            handle.unset_flags(self._lt.torrent_flags.upload_mode | self._lt.torrent_flags.default_dont_download |
                               self._lt.torrent_flags.stop_when_ready)
            handle.resume()
        elif operation == "priorities":
            self._finishing.discard(job_id)
            self._guard(job)
            active = job["status"] in ("Downloading", "Seeding")
            if active:
                handle.pause()
            self._priorities(job, args[1])
            if active:
                self._prepare(job)
                handle.resume()
        elif operation == "recheck":
            self._guard(job)
            self._alerts()
            self._finishing.discard(job_id)
            self._rechecking.add(job_id)
            handle.pause()
            handle.set_flags(self._lt.torrent_flags.stop_when_ready | self._lt.torrent_flags.disable_dht |
                             self._lt.torrent_flags.disable_pex | self._lt.torrent_flags.disable_lsd)
            job["status"] = "Checking"
            job["completed"] = False
            handle.force_recheck()
            # Native checks do not advance while paused. stop_when_ready pauses
            # at the transition out of checking, before peer transfer can start.
            handle.resume()
        elif operation == "peer":
            if not job["approved"] or job["status"] not in ("Downloading", "Metadata", "Seeding"):
                raise TorrentError("Approve and start the torrent before connecting peers")
            host, port = str(args[1]), int(args[2])
            address = ipaddress.ip_address(host)
            if not 1 <= port <= 65535 or self.loopback_only and not address.is_loopback:
                raise TorrentError("Invalid or non-loopback peer address")
            handle.connect_peer((str(address), port))
        else:
            raise TorrentError("Unknown torrent operation")
        self._publish(job)
        self._save()
        return True

    def _priorities(self, job, priorities):
        if len(priorities) != len(job["files"]) or any(type(p) is not int or not 0 <= p <= 7 for p in priorities):
            raise TorrentError("Provide one file priority (0 through 7) per torrent file")
        priorities = [0 if f.get("pad") else p for f, p in zip(job["files"], priorities)]
        self._handles[job["id"]].prioritize_files(priorities)
        for item, priority in zip(job["files"], priorities):
            item["priority"] = priority
        job["selected_size"] = sum(f["size"] for f in job["files"] if f["priority"])

    def _prepare(self, job):
        root = self._guard(job)
        remaining = sum(max(0, f["size"] - (root / f["path"]).stat().st_size)
                        if (root / f["path"]).is_file() else f["size"]
                        for f in job["files"] if f["priority"])
        if shutil.disk_usage(root).free < remaining + 32 * 1024 * 1024:
            raise TorrentError("Not enough free disk space for selected torrent files")
        for item in job["files"]:
            if item["priority"]:
                target = root.joinpath(*item["path"].split("/"))
                _safe_path(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    try:
                        with target.open("xb"):
                            pass
                    except FileExistsError:
                        # Native metadata checking can create an empty file after
                        # pause was requested. Never truncate that owned file.
                        _safe_path(target)
                        if not target.is_file() or target.stat().st_nlink != 1:
                            raise TorrentError("Torrent file path changed during preparation")
                elif not target.is_file():
                    raise TorrentError("Torrent file path is occupied by a directory")
                mark_download(target)
                self._marked[str(target)] = target.stat().st_ino
        self._guard(job)

    def _network(self):
        if not self._listening:
            self._session.apply_settings({"listen_interfaces": "127.0.0.1:0" if self.loopback_only else "0.0.0.0:0,[::]:0"})
            self._listening = True

    def _apply_config(self, job):
        handle = self._handles[job["id"]]
        config, flags = job["config"], self._lt.torrent_flags
        handle.set_download_limit(config["download_limit"])
        handle.set_upload_limit(config["upload_limit"])
        for key, flag in (("sequential", flags.sequential_download),):
            (handle.set_flags if config[key] else handle.unset_flags)(flag)
        active = job["status"] in ("Downloading", "Metadata", "Seeding")
        private = handle.has_metadata() and handle.torrent_file().priv()
        for key, flag in (("dht", flags.disable_dht), ("pex", flags.disable_pex)):
            (handle.unset_flags if config[key] and active and not private and not self.loopback_only else handle.set_flags)(flag)
        self._discovery()

    def _discovery(self):
        enabled = any(j.get("approved") and j.get("status") in ("Downloading", "Metadata", "Seeding")
                      and j.get("config", {}).get("dht") and not j.get("private")
                      for j in self._jobs.values()) and not self.loopback_only
        if enabled != self._dht_enabled:
            self._session.apply_settings({"enable_dht": enabled,
                "dht_bootstrap_nodes": "dht.libtorrent.org:25401" if enabled else ""})
            self._dht_enabled = enabled

    def _details(self, job, handle, *, final=False):
        """Refresh disk safety and provenance even when detail polling was skipped."""
        root = self._guard(job)
        progress = handle.file_progress()
        for item, done in zip(job["files"], progress):
            item["progress"] = min(1.0, done / item["size"]) if item["size"] else 1.0
            if final and item["priority"]:
                path = root.joinpath(*item["path"].split("/"))
                if done < item["size"] or not path.is_file() or path.stat().st_size != item["size"]:
                    raise TorrentError("Completed torrent file is missing or has the wrong size")
                # A cache-flush alert precedes this final durability boundary.
                with path.open("r+b") as output:
                    os.fsync(output.fileno())
                item["progress"] = 1.0
        for parent, _, files in os.walk(root):
            for name in files:
                if name != _MARKER:
                    path = Path(parent) / name
                    inode = path.stat().st_ino
                    if final or self._marked.get(str(path)) != inode:
                        mark_download(path)
                        self._marked[str(path)] = inode
        if final:
            job["progress"] = 1.0
        self._last_detail[job["id"]] = time.monotonic()

    def _complete(self, job, handle):
        # User controls invalidate _finishing before stale alerts are handled.
        if job["status"] not in ("Downloading", "Seeding"):
            return
        status = handle.status()
        if (not status.is_finished or status.total_wanted_done < job["selected_size"]
                or not job["selected_size"] or status.state in
                (status.checking_files, status.checking_resume_data)):
            return
        self._details(job, handle, final=True)
        job["completed"] = True
        ratio = status.all_time_upload / max(1, job["selected_size"])
        limit = job["config"]["ratio_limit"]
        if not job["config"]["seed"] or limit and ratio >= limit:
            handle.pause()
            job.update(status="Completed", download_rate=0, upload_rate=0, peers=0, seeds=0)
        else:
            job["status"] = "Seeding"
        self._publish(job)
        self._save()

    def _alerts(self):
        lt = self._lt
        for alert in self._session.pop_alerts():
            handle = getattr(alert, "handle", None)
            job = next((self._jobs[key] for key, value in self._handles.items() if value == handle), None)
            if not job:
                continue
            if isinstance(alert, lt.metadata_received_alert):
                handle.pause()
                try:
                    self._metadata_ready(job, handle.torrent_file())
                    job.update(status="Awaiting selection", metadata_only=False)
                    self._apply_config(job)
                except Exception as exc:
                    job.update(status="Error", error=str(exc), metadata_only=False)
                self._publish(job)
                self._save()
            elif isinstance(alert, lt.save_resume_data_alert):
                _atomic(self.directory / (job["id"] + ".resume"), bytes(lt.write_resume_data_buf(alert.params)))
            elif isinstance(alert, lt.cache_flushed_alert):
                self._flushing.discard(job["id"])
                finishing = job["id"] in self._finishing
                self._finishing.discard(job["id"])
                if finishing:
                    try:
                        self._complete(job, handle)
                    except Exception as exc:
                        handle.pause()
                        job.update(status="Error", error=str(exc), completed=False)
                        self._publish(job)
            elif isinstance(alert, lt.torrent_checked_alert) and job["id"] in self._rechecking:
                self._rechecking.discard(job["id"])
                handle.pause()
                try:
                    self._details(job, handle)
                    job["status"] = "Paused"
                except Exception as exc:
                    job.update(status="Error", error=str(exc))
                self._publish(job)
                self._save()
            elif isinstance(alert, (lt.file_error_alert, lt.torrent_error_alert)):
                self._finishing.discard(job["id"])
                self._rechecking.discard(job["id"])
                handle.pause()
                job.update(status="Error", error=alert.message())
                self._publish(job)

    def _tick(self):
        for key, handle in list(self._handles.items()):
            job = self._jobs[key]
            if job["status"] not in ("Downloading", "Seeding", "Checking", "Metadata"):
                if any(job.get(k) for k in ("download_rate", "upload_rate", "peers", "seeds")):
                    job.update(download_rate=0, upload_rate=0, peers=0, seeds=0)
                    self._publish(job, files=False)
                continue
            try:
                status = handle.status()
                job.update(download_rate=status.download_payload_rate, upload_rate=status.upload_payload_rate,
                    downloaded=status.all_time_download, uploaded=status.all_time_upload,
                    peers=status.num_peers, seeds=status.num_seeds,
                    pieces_done=status.num_pieces, pieces_total=len(status.pieces) or job["pieces_total"],
                    progress=status.progress if status.has_metadata else 0.0)
                job["trackers"] = [dict(url=t.get("url", ""), verified=t.get("verified", False),
                    message=t.get("message", ""), fails=t.get("fails", 0)) for t in handle.trackers()]
                active = job["status"] in ("Downloading", "Seeding", "Checking")
                details = active and time.monotonic() - self._last_detail.get(key, 0) >= 1.0
                if status.has_metadata and details:
                    self._details(job, handle)
                if job["status"] in ("Downloading", "Seeding", "Checking"):
                    if status.errc.value():
                        raise TorrentError(status.errc.message())
                    if (job["status"] != "Checking" and status.is_finished and status.total_wanted_done >= job["selected_size"] > 0
                            and status.total_wanted >= job["selected_size"]
                            and job["approved"] and not job["metadata_only"]
                            and status.state not in (status.checking_files, status.checking_resume_data)):
                        ratio = status.all_time_upload / max(1, job["selected_size"])
                        limit = job["config"]["ratio_limit"]
                        stopping = not job["config"]["seed"] or limit and ratio >= limit
                        if stopping:
                            handle.pause()
                        if key not in self._flushing and (job["status"] != "Seeding" or stopping):
                            self._finishing.add(key)
                            self._flushing.add(key)
                            handle.flush_cache()
                    elif status.state in (status.checking_files, status.checking_resume_data):
                        # Keep intended Downloading state while the initial verification runs.
                        pass
                if details:
                    self._last_detail[key] = time.monotonic()
                self._publish(job, files=details)
            except Exception as exc:
                self._finishing.discard(key)
                handle.pause()
                job.update(status="Error", error=str(exc))
                self._publish(job)
        self._discovery()

    def _save(self, resume=True):
        payload = dict(version=1, jobs=list(self._jobs.values()))
        _atomic(self.directory / "torrents.json", json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        self._last_save = time.monotonic()
        if resume:
            for handle in self._handles.values():
                handle.save_resume_data(self._lt.save_resume_flags_t.save_info_dict)

    def _shutdown(self):
        if self._session is None:
            return
        self._session.apply_settings({"enable_dht": False, "dht_bootstrap_nodes": ""})
        self._finishing.clear()
        self._rechecking.clear()
        for handle in self._handles.values():
            handle.pause()
            handle.save_resume_data(self._lt.save_resume_flags_t.flush_disk_cache | self._lt.save_resume_flags_t.save_info_dict)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            self._alerts()
            time.sleep(0.05)
        self._save(resume=False)
