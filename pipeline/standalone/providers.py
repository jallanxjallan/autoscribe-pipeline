"""Single-attempt model provider operations."""
from contextlib import contextmanager
from contextvars import ContextVar
import http.client
import json
from pathlib import Path
import ssl

from wire import Failure, encode

CONFIG = Path('/etc/autoscribe-standalone')
BLOCK = 4 * 1024 * 1024
MODEL_CLAIM = ContextVar('model_claim', default=None)


@contextmanager
def model_claim(callback):
    token = MODEL_CLAIM.set(callback)
    try:
        yield
    finally:
        MODEL_CLAIM.reset(token)


def post(host, route, headers, payload, *, operation):
    connection = http.client.HTTPSConnection(host, timeout=90, context=ssl.create_default_context())
    claim = MODEL_CLAIM.get()
    if claim is not None:
        claim()
    try:
        connection.request('POST', route, body=payload, headers=headers)
        with connection.getresponse() as response:
            status = response.status
            raw = response.read(BLOCK + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise Failure(operation + '_transport_error', outcome='unknown') from exc
    finally:
        connection.close()
    if len(raw) > BLOCK:
        raise Failure(operation + '_invalid_receipt', outcome='unknown')
    try:
        body = json.loads(raw)
    except (UnicodeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    return status, body


def credential(name):
    path = CONFIG / name
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ''


def model_text(model, inputs, instructions, parameters):
    token = credential('openai.token')
    if not token:
        raise Failure('openai_credential_unavailable')
    request = dict(model=model, input=inputs['text'], instructions='\n\n'.join(instructions),
                   store=False, **parameters)
    status, body = post('api.openai.com', '/v1/responses',
                        {'Authorization':'Bearer ' + token, 'Content-Type':'application/json'},
                        encode(request).encode(), operation='openai')
    if status != 200:
        raise Failure('openai_http_' + str(status), outcome='unknown' if status >= 500 else 'failed')
    if body.get('status') != 'completed':
        raise Failure('openai_response_incomplete')
    parts = [part['text'] for item in body.get('output', []) if item.get('type') == 'message'
             for part in item.get('content', []) if part.get('type') == 'output_text']
    if not parts:
        raise Failure('openai_no_text')
    return ''.join(parts)

