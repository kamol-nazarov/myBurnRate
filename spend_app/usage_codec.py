"""Compact, lossless codec for usage_keys values (schema 14, "v2" form).

Stored form: BLOB ``00 | mode | tree`` where mode 0 is the raw tree and
mode 1 is zlib(tree), whichever the encoder found smaller (only tried when
the tree is at least 64 bytes). Values written before schema 14 are still
decoded forever: TEXT is plain JSON and other BLOBs are zlib(JSON). The
leading 00 byte cannot start either legacy form (JSON text starts with a
JSON character; zlib starts with its 0x78 header byte).

The tree is a tagged binary encoding of a JSON value: null/bool/int/float
are distinct tags (int is zigzag LEB128 with arbitrary precision, float is
IEEE-754), strings are length-prefixed UTF-8 (surrogatepass, so lone
surrogates survive), and containers carry their element counts. Dict order
is preserved. Only JSON values are supported (str keys; tuples encode as
lists, exactly like json did on the legacy path).

Two append-only registries shrink the common cases. They are size-only:
unknown strings/heads always take the inline/plain tags, so adding entries
is safe but renumbering or removing them would corrupt old rows.

- TOKEN_HEADS: a string ending in ':' + 64 lowercase hex chars (or a bare
  64-char lowercase hex string) stores its head here plus 32 raw bytes
  instead of 64 hex characters.
- INTERNED_STRINGS: short strings that repeat on almost every row (field
  names and model names) store a small integer id.
"""

import json
import struct
import zlib

# Schema 16. This registry is an on-disk format. Never reorder or reuse
# an assigned byte. BLOBs and TEXT are distinct SQLite storage classes,
# so even a literal one-character source name cannot collide with a code.
# The full digest and the value codec are unchanged.
SOURCE_CODES = {
    "claude_local": b"\x01",
    "codex_local": b"\x02",
    "opencode_local": b"\x03",
    "antigravity_local": b"\x04",
    "zcode_local": b"\x05",
    "traycer_local": b"\x06",
    "grok_local": b"\x07",
    "muse_local": b"\x08",
    "copilot_local": b"\x09",
    "qoder_local": b"\x0a",
    "minimax_local": b"\x0b",
}
_SOURCE_NAMES = {code: name for name, code in SOURCE_CODES.items()}


def decode_source(source: str | bytes) -> str:
    return _SOURCE_NAMES[source] if isinstance(source, bytes) else source


TOKEN_HEADS = (
    "claude-message:",
    "codex-counter:",
    "zcode-local:",
    "traycer-fact:",
)
_TOKEN_HEAD_IDS = {head: i for i, head in enumerate(TOKEN_HEADS)}

INTERNED_STRINGS = (
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "ephemeral_1h_input_tokens",
    "ephemeral_5m_input_tokens",
    "input_tokens",
    "output_tokens",
    "model",
    "rank",
    "raw_id",
    "components",
    "field_conflicts",
    "field_ranks",
    "claude-opus-5-5",
    "counter_end",
    "counter_reset",
    "counter_scope",
    "counter_start",
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5",
    "claude-mythos-5-2",
    "claude-fable-5-2",
    "claude-sonnet-5",
    "claude-fable-5-1",
    "claude-fable-5",
)
_INTERNED_IDS = {text: i for i, text in enumerate(INTERNED_STRINGS)}

_V2_PREFIX = b"\x00"
_MODE_RAW = 0
_MODE_ZLIB = 1
_ZLIB_MIN_TREE = 64

_TAG_NULL = 0
_TAG_TRUE = 1
_TAG_FALSE = 2
_TAG_INT = 3
_TAG_FLOAT = 4
_TAG_STRING = 5
_TAG_TOKEN_HEAD = 6
_TAG_TOKEN_INLINE = 7
_TAG_LIST = 8
_TAG_DICT = 9
_TAG_INTERNED = 10
_STRING_TAGS = frozenset(
    {_TAG_STRING, _TAG_TOKEN_HEAD, _TAG_TOKEN_INLINE, _TAG_INTERNED}
)


def _uvarint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _token_parts(text: str):
    """(head, raw32) if text is a hex token, else None.

    The hex check is exact: bytes.fromhex also accepts uppercase and spaces,
    so require the canonical lowercase encoding to reproduce the tail.
    """
    if len(text) < 64:
        return None
    tail = text[-64:]
    try:
        raw = bytes.fromhex(tail)
    except ValueError:
        return None
    if len(raw) != 32 or raw.hex() != tail:
        return None
    if len(text) == 64:
        return "", raw
    if text[-65] != ":":
        return None
    return text[:-64], raw


def _encode_string(text: str, out: bytearray) -> None:
    token = _token_parts(text)
    if token is not None:
        head, raw = token
        head_id = _TOKEN_HEAD_IDS.get(head)
        if head_id is not None:
            out.append(_TAG_TOKEN_HEAD)
            out += _uvarint(head_id)
        else:
            head_bytes = head.encode("utf-8", "surrogatepass")
            out.append(_TAG_TOKEN_INLINE)
            out += _uvarint(len(head_bytes))
            out += head_bytes
        out += raw
        return
    interned_id = _INTERNED_IDS.get(text)
    if interned_id is not None:
        out.append(_TAG_INTERNED)
        out += _uvarint(interned_id)
        return
    data = text.encode("utf-8", "surrogatepass")
    out.append(_TAG_STRING)
    out += _uvarint(len(data))
    out += data


def _encode_value(value, out: bytearray) -> None:
    if value is None:
        out.append(_TAG_NULL)
    elif value is True:
        out.append(_TAG_TRUE)
    elif value is False:
        out.append(_TAG_FALSE)
    elif isinstance(value, int):
        zigzag = (value << 1) if value >= 0 else ((-value << 1) - 1)
        out.append(_TAG_INT)
        out += _uvarint(zigzag)
    elif isinstance(value, float):
        out.append(_TAG_FLOAT)
        out += struct.pack(">d", value)
    elif isinstance(value, str):
        _encode_string(value, out)
    elif isinstance(value, (list, tuple)):
        out.append(_TAG_LIST)
        out += _uvarint(len(value))
        for item in value:
            _encode_value(item, out)
    elif isinstance(value, dict):
        out.append(_TAG_DICT)
        out += _uvarint(len(value))
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"usage codec requires str dict keys, got {type(key).__name__}"
                )
            _encode_string(key, out)
            _encode_value(item, out)
    else:
        raise TypeError(f"usage codec cannot encode {type(value).__name__}")


def encode(value) -> bytes:
    """Encode a JSON value in v2 form (always BLOB)."""
    tree = bytearray()
    _encode_value(value, tree)
    if len(tree) >= _ZLIB_MIN_TREE:
        compressed = zlib.compress(bytes(tree), 6)
        if len(compressed) < len(tree):
            return _V2_PREFIX + bytes([_MODE_ZLIB]) + compressed
    return _V2_PREFIX + bytes([_MODE_RAW]) + bytes(tree)


def _read_uvarint(buf: bytes, pos: int):
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated usage value")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7


def _decode_string(buf: bytes, pos: int, tag: int):
    if tag == _TAG_STRING:
        length, pos = _read_uvarint(buf, pos)
        end = pos + length
        if end > len(buf):
            raise ValueError("truncated usage value")
        return buf[pos:end].decode("utf-8", "surrogatepass"), end
    if tag == _TAG_TOKEN_HEAD:
        head_id, pos = _read_uvarint(buf, pos)
        if head_id >= len(TOKEN_HEADS) or pos + 32 > len(buf):
            raise ValueError("invalid token in usage value")
        return TOKEN_HEADS[head_id] + buf[pos : pos + 32].hex(), pos + 32
    if tag == _TAG_TOKEN_INLINE:
        length, pos = _read_uvarint(buf, pos)
        end = pos + length
        if end + 32 > len(buf):
            raise ValueError("truncated usage value")
        head = buf[pos:end].decode("utf-8", "surrogatepass")
        return head + buf[end : end + 32].hex(), end + 32
    if tag == _TAG_INTERNED:
        string_id, pos = _read_uvarint(buf, pos)
        if string_id >= len(INTERNED_STRINGS):
            raise ValueError("invalid interned string in usage value")
        return INTERNED_STRINGS[string_id], pos
    raise ValueError(f"invalid string tag {tag} in usage value")


def _decode_value(buf: bytes, pos: int):
    if pos >= len(buf):
        raise ValueError("truncated usage value")
    tag = buf[pos]
    pos += 1
    if tag == _TAG_NULL:
        return None, pos
    if tag == _TAG_TRUE:
        return True, pos
    if tag == _TAG_FALSE:
        return False, pos
    if tag == _TAG_INT:
        zigzag, pos = _read_uvarint(buf, pos)
        return (zigzag >> 1) ^ -(zigzag & 1), pos
    if tag == _TAG_FLOAT:
        if pos + 8 > len(buf):
            raise ValueError("truncated usage value")
        return struct.unpack_from(">d", buf, pos)[0], pos + 8
    if tag in _STRING_TAGS:
        return _decode_string(buf, pos, tag)
    if tag == _TAG_LIST:
        count, pos = _read_uvarint(buf, pos)
        items = []
        for _ in range(count):
            item, pos = _decode_value(buf, pos)
            items.append(item)
        return items, pos
    if tag == _TAG_DICT:
        count, pos = _read_uvarint(buf, pos)
        result = {}
        for _ in range(count):
            if pos >= len(buf) or buf[pos] not in _STRING_TAGS:
                raise ValueError("dict key in usage value is not a string")
            key, pos = _decode_string(buf, pos + 1, buf[pos])
            value, pos = _decode_value(buf, pos)
            result[key] = value
        return result, pos
    raise ValueError(f"invalid tag {tag} in usage value")


def decode(stored):
    """Decode a v2 BLOB, or either legacy stored form (TEXT JSON, zlib JSON)."""
    if isinstance(stored, (bytes, bytearray)):
        data = bytes(stored)
        if data[:1] == _V2_PREFIX:
            if len(data) < 2:
                raise ValueError("truncated usage value")
            if data[1] not in (_MODE_RAW, _MODE_ZLIB):
                raise ValueError(f"invalid usage codec mode {data[1]}")
            tree = zlib.decompress(data[2:]) if data[1] == _MODE_ZLIB else data[2:]
            value, pos = _decode_value(tree, 0)
            if pos != len(tree):
                raise ValueError("trailing bytes in usage value")
            return value
        stored = zlib.decompress(data).decode("utf-8")
    return json.loads(stored)
