"""Ephemeral references and durable job and sidecar evidence."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock, Lock
import time

from redis_local import RedisClient
from wire import Failure, encode, require

ROOT = Path('/var/lib/autoscribe-standalone')
TTL = 3600
EXTENSION = 86400


def update(path, value):
    with NamedTemporaryFile(dir=path.parent, prefix='.receipt-', delete=False) as output:
        output.write(encode(value).encode())
        output.flush()
        os.fsync(output.fileno())
    os.replace(output.name, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Job:
    def __init__(self, identity):
        self.identity = identity
        self.path = ROOT / identity
        self.marker = self.path / 'job.json'
        self.namespace = f'standalone:{identity}'
        self.redis = RedisClient()
        self.evidence_lock = RLock()
        self.retention_lock = Lock()

    def reserve(self):
        try:
            self.path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise Failure('job_already_exists') from exc
        descriptor = os.open(ROOT, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self.status = dict(job_id=self.identity, status='loading', last_confirmed='reserved', completed_items=[])
        self.expires_at = int(time.time()) + TTL
        self.retention_deadline = self.expires_at
        self.save()

    def save(self, **fields):
        with self.evidence_lock:
            self.status.update(fields)
            update(self.marker, self.status)

    def load(self):
        require(self.marker.is_file(), 'job_record_unavailable')
        return json.loads(self.marker.read_bytes())

    def key(self, name):
        return f'{self.namespace}:{name}'

    def store(self, name, value):
        data = encode(value)
        with self.retention_lock:
            deadline = self.expires_at if name == 'active' else self.retention_deadline
            require(self.redis.command('SET', self.key(name), data, 'EXAT', deadline, 'NX') == 'OK',
                    'redis_key_already_exists')

    def get(self, name, *, optional=False):
        value = self.redis.command('GET', self.key(name))
        if value is None:
            require(optional, 'redis_value_unavailable')
            return None
        return json.loads(value)

    def require_active(self):
        require(self.get('active') is True, 'job_not_active')

    def extend(self):
        with self.evidence_lock:
            self.load()
        with self.retention_lock:
            deadline = int(time.time()) + EXTENSION
            cursor = '0'
            total = 0
            self.retention_deadline = deadline
            while True:
                cursor, keys = self.redis.command('SCAN', cursor, 'MATCH', self.key('*'), 'COUNT', 256)
                retained = [key for key in keys if not key.endswith((':active', ':queue'))]
                if retained:
                    total += self.redis.command('EVAL',
                        "local n=0; for _,key in ipairs(KEYS) do n=n+redis.call('EXPIREAT',key,ARGV[1]) end; return n",
                        len(retained), *retained, deadline)
                if cursor == '0':
                    return dict(type='retention', job_id=self.identity, expires_at=deadline, extended_keys=total)

    def evidence(self, identity, record):
        with self.evidence_lock:
            update(self.path / (identity + '.json'), record)

    def sidecar(self, identity):
        return json.loads((self.path / (identity + '.json')).read_bytes())

    def inspect(self):
        with self.evidence_lock:
            status = self.status if hasattr(self, 'status') and self.marker.is_file() else self.load()
            yield dict(type='job', **status)
            for path in sorted(self.path.glob('obj_*.json')):
                yield {'type': 'sidecar'} | json.loads(path.read_bytes())
