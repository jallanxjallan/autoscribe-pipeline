"""Bounded local request streaming and independent control/submission admission."""
from concurrent.futures import ThreadPoolExecutor
import socket
import socketserver
import struct
from threading import BoundedSemaphore
import time

from wire import JOB, frame, match, read

CLASSIFIERS = 8
CONTROL_SLOTS = 2
HEADER_SECONDS = 10
UPLOAD_SECONDS = 300
OUTPUT_SECONDS = 60


class Peer:
    def __init__(self, connection):
        self.connection = connection
        self.buffer = bytearray()
        self.deadline = time.monotonic() + HEADER_SECONDS

    def set_deadline(self, seconds):
        self.deadline = time.monotonic() + seconds

    def recv(self, size):
        wait = self.deadline - time.monotonic()
        if wait <= 0:
            raise TimeoutError
        self.connection.settimeout(wait)
        return self.connection.recv(size)

    def readline(self, limit):
        checked = 0
        while True:
            end = self.buffer.find(b'\n', checked, limit)
            if end >= 0 or len(self.buffer) >= limit:
                stop = end + 1 if end >= 0 else limit
                break
            checked = len(self.buffer)
            data = self.recv(min(65536, limit - checked))
            if not data:
                stop = checked
                break
            self.buffer.extend(data)
        result = bytes(self.buffer[:stop])
        del self.buffer[:stop]
        return result

    def read(self, size):
        if self.buffer:
            result = bytes(self.buffer[:size])
            del self.buffer[:size]
            return result
        return self.recv(size)

    def reply(self, record):
        wait = self.deadline - time.monotonic()
        if wait <= 0:
            raise TimeoutError
        self.connection.settimeout(wait)
        self.connection.sendall(frame(record))


class Capacity:
    def __init__(self, size, name):
        self.slots = BoundedSemaphore(size)
        self.pool = ThreadPoolExecutor(max_workers=size, thread_name_prefix=name)

    def submit(self, action, *args):
        if not self.slots.acquire(blocking=False):
            return False
        try:
            self.pool.submit(self._run, action, args)
        except BaseException:
            self.slots.release()
            raise
        return True

    def _run(self, action, args):
        try:
            action(*args)
        finally:
            self.slots.release()


class Server(socketserver.UnixStreamServer):
    request_queue_size = 16

    def __init__(self, address, uid, max_jobs, operate, on_error):
        super().__init__(address, None)
        self.uid = uid
        self.classifiers = Capacity(CLASSIFIERS, 'asc-admission')
        self.control = Capacity(CONTROL_SLOTS, 'asc-control')
        self.jobs = Capacity(max_jobs, 'asc-job')
        self.operate = operate
        self.on_error = on_error

    def close_peer(self, peer):
        try:
            peer.connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        self.close_request(peer.connection)

    def process_request(self, connection, _address):
        try:
            peer = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        except OSError:
            self.close_request(connection)
            return
        if struct.unpack('3i', peer)[1] != self.uid:
            self.close_request(connection)
            return
        peer = Peer(connection)
        if not self.classifiers.submit(self.classify, peer):
            self.busy(peer, None, 'admission_busy')

    def busy(self, peer, identity, code):
        try:
            peer.set_deadline(0.1)
            peer.reply(dict(type='error', component='autoscribe-standalone', operation='intake',
                            job_id=identity, error=code, outcome='failed', last_confirmed='none',
                            completed_items=0, accepted_handoffs=0, confirmed_exports=0))
        except OSError:
            pass
        finally:
            self.close_peer(peer)

    def classify(self, peer):
        try:
            row, raw = read(peer)
            if row is None:
                self.close_peer(peer)
                return
        except Exception as exc:
            try:
                self.on_error(peer, None, exc)
            finally:
                self.close_peer(peer)
            return
        control = row.get('type') == 'control'
        capacity = self.control if control else self.jobs
        if not capacity.submit(self.run_peer, peer, row, raw, control):
            identity = row.get('job_id') if match(JOB, row.get('job_id')) else None
            self.busy(peer, identity, 'control_busy' if control else 'job_busy')

    def run_peer(self, peer, row, raw, control):
        try:
            peer.set_deadline(HEADER_SECONDS if control else UPLOAD_SECONDS)
            self.operate(peer, row, raw, control)
        finally:
            self.close_peer(peer)
