"""Minimal protobuf wire codec for the Tieba App messages used here."""

import hashlib
from collections import defaultdict


class WireError(ValueError):
    pass


def _varint(value):
    if not 0 <= value < 1 << 64:
        raise WireError("protobuf integer out of range")
    result = bytearray()
    while value > 127:
        result.append(128 | (value & 127))
        value >>= 7
    result.append(value)
    return bytes(result)


def field(number, value):
    if not 1 <= number < 1 << 29:
        raise WireError("invalid protobuf field number")
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    if isinstance(value, str):
        value = value.encode("utf-8")
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def _read_varint(buf, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(buf):
            break
        byte = buf[pos]
        pos += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise WireError("invalid or truncated protobuf varint")


class Message:
    def __init__(self, data):
        self._fields = defaultdict(list)
        pos = 0
        groups = []
        while pos < len(data):
            key, pos = _read_varint(data, pos)
            number, wire = key >> 3, key & 7
            if not 1 <= number < 1 << 29:
                raise WireError("invalid protobuf field number")
            if wire == 3:
                if len(groups) >= 32:
                    raise WireError("too many nested protobuf groups")
                groups.append(number)
                continue
            if wire == 4:
                if not groups or groups.pop() != number:
                    raise WireError("unbalanced protobuf group")
                continue
            if wire == 0:
                value, pos = _read_varint(data, pos)
            else:
                if wire == 2:
                    length, pos = _read_varint(data, pos)
                elif wire in (1, 5):
                    length = 8 if wire == 1 else 4
                else:
                    raise WireError("unsupported protobuf wire type")
                end = pos + length
                if end > len(data):
                    raise WireError("truncated protobuf field")
                value = data[pos:end]
                pos = end
            if not groups:
                self._fields[number, wire].append(value)
        if groups:
            raise WireError("unterminated protobuf group")

    def number(self, number, default=0):
        values = self._fields.get((number, 0))
        return values[-1] if values else default

    def has_message(self, number):
        return bool(self._fields.get((number, 2)))

    def string(self, number):
        values = self._fields.get((number, 2))
        return values[-1].decode("utf-8", errors="replace") if values else ""

    def child(self, number):
        # Singular protobuf messages merge when the same field occurs more than once.
        return Message(b"".join(self._fields.get((number, 2), ())))

    def children(self, number):
        for value in self._fields.get((number, 2), ()):
            try:
                yield Message(value)
            except WireError:
                continue


def app_sign(params):
    canonical = "".join(f"{key}={params[key]}" for key in sorted(params) if key != "sign")
    return hashlib.md5((canonical + "tiebaclient!!!").encode("utf-8")).hexdigest().upper()

