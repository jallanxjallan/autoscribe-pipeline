"""Synchronous single-attempt HTTPS emitter.v1 client."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import http.client
import io
import json
import re
import socket
import ssl
from threading import BoundedSemaphore
import time
from urllib.parse import urlsplit

SCHEMA = 'emitter.v1'
MIME = 'application/x-ndjson'
MAX_CONTENT_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 41 * 1024 * 1024
MAX_REPLY_BYTES = 16 * 1024
DEADLINE_SECONDS = 15
SAFE_CODE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}')
TOKEN = re.compile(r'[a-zA-Z0-9._~+/=-]+')
DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='emitter-dns')
DNS_SLOTS = BoundedSemaphore(4)


class HandoffError(Exception):
    def __init__(self, code, status, *, receiver_code=None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.receiver_code = receiver_code


def endpoint(url):
    if url is None:
        return None
    if not isinstance(url, str) or len(url) > 2048 or not all('!' <= char <= '~' for char in url):
        raise ValueError('invalid_emitter_webhook_url')
    value = urlsplit(url)
    if (value.scheme != 'https' or not value.hostname or '\\' in url or '#' in url
            or '?' in url or value.username is not None or value.password is not None or value.port == 0):
        raise ValueError('invalid_emitter_webhook_url')
    return value


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate reply field')
    return result


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _address(host, port, deadline):
    if not DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    try:
        future = DNS.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except BaseException:
        DNS_SLOTS.release()
        raise
    future.add_done_callback(lambda _: DNS_SLOTS.release())
    return future.result(timeout=_remaining(deadline))[0]


class DeadlineReader(io.RawIOBase):
    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline
        self.remaining_bytes = 1024 * 1024

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.remaining_bytes <= 0:
            raise HandoffError('emitter_response_too_large', 'unknown')
        self.connection.settimeout(_remaining(self.deadline))
        length = self.connection.recv_into(buffer, min(len(buffer), self.remaining_bytes))
        self.remaining_bytes -= length
        return length

    def makefile(self, mode):
        return io.BufferedReader(self)


def _interpret(status, data, request):
    if len(data) > MAX_REPLY_BYTES:
        raise HandoffError('emitter_reply_too_large', 'unknown')
    if not data.endswith(b'\n') or data.count(b'\n') != 1 or b'\r' in data:
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown')
    try:
        reply = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_fields)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown') from exc
    if not isinstance(reply, dict):
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown')
    if reply.get('schema') != SCHEMA or reply.get('object_id') != request['object_id']:
        raise HandoffError('emitter_acknowledgement_mismatch', 'unknown')
    if 400 <= status < 500 and reply.get('type') == 'error' and set(reply) == {
            'type', 'schema', 'object_id', 'code', 'message'}:
        code = reply['code']
        if isinstance(code, str) and code.strip() and isinstance(reply['message'], str):
            safe_code = code if SAFE_CODE.fullmatch(code) else None
            raise HandoffError('emitter_rejected', 'rejected', receiver_code=safe_code)
    if status != 202 or reply.get('type') != 'accepted' or set(reply) != {
            'type', 'schema', 'object_id', 'sha256', 'receipt_id'}:
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown')
    if reply['sha256'] != request['sha256']:
        raise HandoffError('emitter_acknowledgement_mismatch', 'unknown')
    receipt = reply['receipt_id']
    if not isinstance(receipt, str) or not receipt.strip():
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown')
    try:
        receipt.encode('utf-8')
    except UnicodeError as exc:
        raise HandoffError('emitter_invalid_acknowledgement', 'unknown') from exc
    return receipt


def emit(request, *, webhook, token, claim):
    """Return a durable Emitter receipt, without retry or transport fallback."""
    if webhook is None or not token:
        raise HandoffError('emitter_configuration_unavailable', 'unavailable')
    if not TOKEN.fullmatch(token):
        raise HandoffError('emitter_credential_invalid', 'unavailable')
    if len(request['content'].encode('utf-8')) > MAX_CONTENT_BYTES:
        raise HandoffError('emitter_content_too_large', 'failed')
    data = (json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')
    if len(data) > MAX_REQUEST_BYTES:
        raise HandoffError('emitter_request_too_large', 'failed')
    path = webhook.path or '/'
    headers = (f'POST {path} HTTP/1.1\r\nHost: {webhook.netloc}\r\nAuthorization: Bearer {token}\r\n'
               f'Content-Type: {MIME}\r\nAccept: {MIME}\r\nContent-Length: {len(data)}\r\n'
               'Connection: close\r\n\r\n').encode('ascii')
    deadline = time.monotonic() + DEADLINE_SECONDS
    claim()
    try:
        context = ssl.create_default_context()
        family, kind, proto, _, address = _address(webhook.hostname, webhook.port or 443, deadline)
        with socket.socket(family, kind, proto) as raw:
            raw.settimeout(_remaining(deadline))
            raw.connect(address)
            with context.wrap_socket(raw, server_hostname=webhook.hostname, do_handshake_on_connect=False) as tls:
                tls.settimeout(_remaining(deadline))
                tls.do_handshake()
                claim()
                tls.settimeout(_remaining(deadline))
                try:
                    tls.sendall(headers)
                    tls.settimeout(_remaining(deadline))
                    tls.sendall(data)
                    with http.client.HTTPResponse(DeadlineReader(tls, deadline), method='POST') as response:
                        response.begin()
                        length = response.length
                        if length is not None and length > MAX_REPLY_BYTES:
                            raise HandoffError('emitter_reply_too_large', 'unknown')
                        reply = response.read(MAX_REPLY_BYTES + 1)
                        if length is not None and len(reply) != length:
                            raise HandoffError('emitter_acknowledgement_lost', 'unknown')
                        return _interpret(response.status, reply, request)
                except TimeoutError as exc:
                    raise HandoffError('emitter_acknowledgement_timeout', 'unknown') from exc
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    raise HandoffError('emitter_acknowledgement_lost', 'unknown') from exc
    except (TimeoutError, FutureTimeout) as exc:
        raise HandoffError('emitter_connect_timeout', 'unavailable') from exc
    except (OSError, IndexError) as exc:
        raise HandoffError('emitter_connect_failed', 'unavailable') from exc
