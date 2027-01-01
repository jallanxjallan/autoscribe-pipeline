#!/usr/bin/env python3
"""Join a document and a response without changing either."""
import json
import sys

document, response = json.load(sys.stdin)
sys.stdout.buffer.write((document + '\n\n' + response).encode())
