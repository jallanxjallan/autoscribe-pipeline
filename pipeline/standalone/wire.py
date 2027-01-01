"""Byte-preserving standalone NDJSON framing."""
import hashlib
import json
import re

SCHEMA = 'asc.standalone.v1'
LIMIT = 8 * 1024 * 1024
TRANSFER = 64 * 1024 * 1024
JOB = re.compile(r'[0-7][0-9A-HJKMNP-TV-Z]{25}')
KEY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}')
SLUG = re.compile(r'[a-z][a-z0-9]*(?:[-_][a-zA-Z0-9]+)*')
REVISION = re.compile(r'(?:[a-f0-9]{40}|[a-f0-9]{64})')
SHA = re.compile(r'[a-f0-9]{64}')


class Failure(ValueError):
    def __init__(self, code, *, outcome='failed', **details):
        super().__init__(code)
        self.code = code
        self.outcome = outcome
        self.details = details


def require(condition, code):
    if not condition:
        raise Failure(code)


def fields(value, *keys):
    return isinstance(value, dict) and set(value) == set(keys)


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def frame(value):
    return (encode(value) + '\n').encode()


def unique(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, 'duplicate_json_field')
        result[name] = value
    return result


def invalid_constant(_):
    raise Failure('invalid_json_constant')


def read(stream):
    raw = stream.readline(LIMIT + 1)
    if not raw:
        return None, None
    require(len(raw) <= LIMIT and raw.endswith(b'\n') and b'\r' not in raw, 'invalid_frame')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid_constant)
        require(isinstance(value, dict), 'invalid_frame')
        encode(value).encode()
    except (UnicodeError, json.JSONDecodeError, OverflowError, ValueError, RecursionError) as exc:
        if isinstance(exc, Failure):
            raise
        raise Failure('invalid_frame') from exc
    return value, raw


def transfer(stream, manifest, initial, kind, record_type):
    job = manifest.get('job_id')
    require(fields(manifest, 'type', 'schema', 'job_id', 'stream') and
            manifest == dict(type='manifest', schema=SCHEMA, job_id=job, stream=kind)
            and match(JOB, job), 'invalid_manifest')
    usage = len(initial)
    count = 0
    digest = hashlib.sha256()
    while True:
        value, raw = read(stream)
        require(value is not None, 'missing_transfer_end')
        usage += len(raw)
        require(usage <= TRANSFER, 'transfer_too_large')
        if value.get('type') == 'transfer_end':
            require(value == dict(type='transfer_end', job_id=job, count=count, sha256=digest.hexdigest())
                    and type(value.get('count')) is int, 'invalid_transfer_end')
            return
        require(count < 1000 and value.get('type') == record_type and value.get('job_id') == job,
                'invalid_transfer_record')
        count += 1
        digest.update(raw)
        yield value
