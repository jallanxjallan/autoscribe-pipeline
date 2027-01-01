#!/usr/bin/env python3
"""Compose raw Markdown fragments."""
import json
import re
import sys
from types import SimpleNamespace

LIMIT = 4194304


def raw_markdown(text):
    """Reject an unclosed raw fence; explicit fence wrapping preserves it safely."""
    opened = None
    for line in text.splitlines():
        match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if not match:
            continue
        fence, tail = match.groups()
        if opened is None:
            opened = (fence[0], len(fence))
        elif fence[0] == opened[0] and len(fence) >= opened[1] and not tail.strip():
            opened = None
    if opened is not None:
        raise ValueError('Unclosed raw Markdown fence; select wrap=fence')


def compose(configuration):
    pieces = [configuration.prefix]
    for index, part in enumerate(configuration.parts):
        text = part.text
        if not isinstance(text, str):
            raise ValueError('Selected source/result has no compatible text')
        if part.wrap == 'fence':
            longest = max((len(m.group()) for m in re.finditer(r'`+', text)), default=0)
            fence = '`' * max(3, longest + 1)
            text = fence + '\n' + text + ('' if text.endswith('\n') else '\n') + fence
        else:
            raw_markdown(text)
        heading = '' if part.heading is None else '## ' + re.sub(r'([\\`*_{}\[\]<>()#!|])', r'\\\1', part.heading) + '\n\n'
        pieces.extend(([configuration.separator] if index else []) + [heading, part.prefix, text, part.suffix])
        if sum(len(p.encode('utf-8')) for p in pieces) > LIMIT:
            raise ValueError('Composition exceeds the existing output limit')
    pieces.append(configuration.suffix)
    return ''.join(pieces)


sys.stdout.buffer.write(compose(json.load(sys.stdin, object_hook=lambda d: SimpleNamespace(**d))).encode())
