"""Deliver a second launch to the process that holds this user's queue lock."""

import hashlib
import json
import ntpath
import os
import time

from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket


MAX_MESSAGE = 128 * 1024
MAX_LAUNCH_URLS = 200


def pipe_name(directory):
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(directory.resolve())))).hexdigest()
    return 'wayline-launch-' + key


def forward_launch(directory, arguments):
    packet = json.dumps({'urls': arguments.add, 'torrent': getattr(arguments, 'torrent', ''),
                         'folder': arguments.folder, 'queue': arguments.queue,
                         'later': arguments.later}).encode() + b'\n'
    if len(packet) > MAX_MESSAGE:
        raise ValueError('This group of links is too large. Send fewer links at once.')
    deadline = time.monotonic() + 4
    socket = QLocalSocket()
    try:
        while True:
            socket.connectToServer(pipe_name(directory))
            if socket.waitForConnected(200):
                break
            if time.monotonic() >= deadline:
                raise ValueError('The open copy of VeloGet could not receive this request.')
            socket.abort()
            time.sleep(0.08)
        socket.write(packet)
        socket.flush()
        deadline = time.monotonic() + 5
        while not socket.canReadLine():
            if time.monotonic() >= deadline or not socket.waitForReadyRead(5000):
                raise ValueError('VeloGet did not confirm the request. Check the open queue before trying again.')
        reply = bytes(socket.readLine()).decode('utf-8', errors='replace').strip()
        if reply != 'OK':
            raise ValueError(reply or 'VeloGet could not accept the request.')
    finally:
        socket.close()


class LaunchServer(QLocalServer):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.newConnection.connect(self.accept_requests)
        if not self.listen(pipe_name(window.manager.directory)):
            window.notify('Another launch cannot connect to this window. ' + self.errorString())

    def accept_requests(self):
        while self.hasPendingConnections():
            socket = self.nextPendingConnection()
            socket.setReadBufferSize(MAX_MESSAGE + 1)
            socket.disconnected.connect(socket.deleteLater)
            QTimer.singleShot(6000, socket, socket.abort)
            socket.readyRead.connect(lambda peer=socket: self.read_request(peer))
            if socket.bytesAvailable():
                self.read_request(socket)

    def read_request(self, socket):
        if socket.property('handled'):
            return
        if socket.bytesAvailable() > MAX_MESSAGE:
            socket.abort()
            return
        if not socket.canReadLine():
            return
        socket.setProperty('handled', True)
        try:
            payload = json.loads(bytes(socket.readLine()))
            if not isinstance(payload, dict):
                raise ValueError('Invalid launch request.')
            urls, folder, queue, later = (payload.get(k) for k in ('urls', 'folder', 'queue', 'later'))
            if (not isinstance(urls, list) or len(urls) > MAX_LAUNCH_URLS
                    or not all(isinstance(url, str) for url in urls)
                    or not isinstance(folder, str) or len(folder) > 8_192
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in folder)
                    or not isinstance(queue, str) or len(queue) > 48
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in queue)
                    or type(later) is not bool):
                raise ValueError('Invalid launch request.')
            folder = folder.strip()
            if folder:
                drive, _ = ntpath.splitdrive(folder)
                if folder.startswith('\\\\') or (os.name == 'nt' and ntpath.isabs(folder) and not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ':')):
                    raise ValueError('Choose a local folder for downloads.')
            if self.window.quit_requested:
                raise ValueError('VeloGet is closing. Try again after it exits.')
            torrent = payload.get('torrent', '')
            if torrent != '':
                from torrent_links import validate_source
                source = validate_source(torrent)
                QTimer.singleShot(0, lambda: self.window.open_torrents(source=source))
            if urls:
                jobs = self.window.manager.add(urls, folder=folder, queue=queue.strip() or 'Main', hold=later)
                self.window._start_and_present_jobs(jobs, open_monitor=not later)
            else:
                self.window.show_from_tray()
            reply = 'OK'
        except (OSError, ValueError) as exc:
            reply = str(exc).replace('\n', ' ')[:400]
        socket.write((reply + '\n').encode())
        socket.disconnectFromServer()
