"""RESP transport adapted from pipeline/app/autoscribe/redis_runtime.py."""
import socket


class RedisError(RuntimeError):
    pass


class RedisClient:
    def __init__(self, path="/run/autoscribe-standalone-redis/redis.sock", timeout=5):
        self.path = path
        self.timeout = timeout

    @staticmethod
    def _encode(parts: tuple[object, ...]) -> bytes:
        encoded = [f"*{len(parts)}\r\n".encode()]
        for part in parts:
            data = str(part).encode("utf-8")
            encoded.append(f"${len(data)}\r\n".encode())
            encoded.append(data + b"\r\n")
        return b"".join(encoded)

    @staticmethod
    def _readline(f) -> bytes:
        line = f.readline()
        if not line.endswith(b"\r\n"):
            raise RedisError("short Redis reply")
        return line[:-2]

    @classmethod
    def _read_reply(cls, f):
        prefix = f.read(1)
        if prefix == b"+":
            return cls._readline(f).decode("utf-8")
        if prefix == b":":
            return int(cls._readline(f))
        if prefix == b"$":
            length = int(cls._readline(f))
            if length == -1:
                return None
            data = f.read(length)
            if f.read(2) != b"\r\n":
                raise RedisError("malformed bulk reply")
            return data.decode("utf-8")
        if prefix == b"*":
            length = int(cls._readline(f))
            if length == -1:
                return None
            return [cls._read_reply(f) for _ in range(length)]
        if prefix == b"-":
            raise RedisError(cls._readline(f).decode("utf-8"))
        raise RedisError(f"unsupported Redis reply prefix: {prefix!r}")

    def command(self, *parts: object):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(self.timeout)
            connection.connect(self.path)
            connection.sendall(self._encode(parts))
            with connection.makefile("rb") as replies:
                return self._read_reply(replies)
