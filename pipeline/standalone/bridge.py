"""Private NDJSON tunnel for the authorized Biznet operator."""
import socket
import sys
from threading import Thread


def upload(connection):
    try:
        while data := sys.stdin.buffer.read1(65536):
            connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
    except OSError:
        # Admission may have rejected the request while input is still arriving.
        # Keep the read side alive so the rejection reaches the operator.
        return


def main():
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect('/run/autoscribe-standalone/submit.sock')
            Thread(target=upload, args=(connection,), daemon=True).start()
            while data := connection.recv(65536):
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
        return 0
    except OSError:
        print('Standalone AutoScribe bridge disconnected.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
