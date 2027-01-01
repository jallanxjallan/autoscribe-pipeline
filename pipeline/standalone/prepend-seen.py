#!/usr/bin/env python3
import sys
sys.stdout.buffer.write(b'I have seen this\n\n' + sys.stdin.buffer.read())
