"""WS2: v2 usage codec (spend_app.usage_codec) — lossless, legacy forms kept.

Legacy stored forms (TEXT JSON and zlib-compressed JSON, as written before
schema 14) must decode forever; v2 round-trips must be exact, including
int/float/bool type distinctions and dict key order.
"""

import json
import random
import struct
import zlib

import pytest

from spend_app.usage_codec import decode, encode

HEX64 = "0123456789abcdef" * 4


def strict_eq(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return struct.pack(">d", a) == struct.pack(">d", b)
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return list(a) == list(b) and all(strict_eq(a[k], b[k]) for k in a)
    return a == b


def legacy_text(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def legacy_blob(value) -> bytes:
    return zlib.compress(legacy_text(value).encode("utf-8"), 6)


EDGE_VALUES = [
    None,
    True,
    False,
    0,
    1,
    -1,
    1.0,
    -0.0,
    1e308,
    5e-324,
    float("inf"),
    float("-inf"),
    float("nan"),
    2**63,
    -(2**63),
    2**70,
    -(2**100),
    10**40,
    "",
    "plain",
    "éclair \U0001f600",
    "\ud800 lone surrogate",
    "a" * 63,
    "a" * 64,
    "a" * 65,
    HEX64,
    "claude-message:" + HEX64,
    "codex-counter:" + HEX64,
    "unknown-head:" + HEX64,
    ":" + HEX64,
    "UPPER:" + HEX64.upper(),
    "mixed:" + "Ab" * 32,
    "short:" + HEX64[:63],
    "long:" + HEX64 + "a",
    "prefix-" + HEX64 + "-suffix",
    "x:" + HEX64 + ":tail",
    "input_tokens",
    "claude-opus-5-5",
    [],
    {},
    [1, 1.0, True, "1", None],
    [[None, "claude-message:" + HEX64, "claude-message:" + "f" * 64]],
    {"raw_id": "claude-message:" + HEX64, "rank": [1793304145.909, 1, 0]},
    {"b": 1, "a": [True, {"z": 1.0, "y": 2}]},
    {"k:" + HEX64: "v", "input_tokens": [1.5, 1]},
    {"nested": {"deep": [{"x": -0.0}, [False, 2**65]]}},
]


@pytest.mark.parametrize("value", EDGE_VALUES)
def test_edge_values_round_trip_exactly(value):
    encoded = encode(value)
    assert isinstance(encoded, bytes)
    assert encoded[:1] == b"\x00"
    assert strict_eq(decode(encoded), value)


def test_bool_int_float_stay_distinct():
    for value, expected_type in ((True, bool), (1, int), (1.0, float)):
        decoded = decode(encode(value))
        assert type(decoded) is expected_type
        assert strict_eq(decoded, value)
    assert not strict_eq(decode(encode(True)), 1)
    assert not strict_eq(decode(encode(1)), 1.0)


def test_dict_key_order_preserved():
    value = {"z": 1, "a": 2, "m": {"y": 3, "b": 4}}
    assert list(decode(encode(value))) == ["z", "a", "m"]
    assert list(decode(encode(value))["m"]) == ["y", "b"]


@pytest.mark.parametrize("value", EDGE_VALUES)
def test_legacy_forms_decode_forever(value):
    # The legacy encoder sorted dict keys, so the object old decode produced
    # is json.loads of the sorted text; compare against exactly that.
    expected_old = json.loads(legacy_text(value))
    assert strict_eq(decode(legacy_text(value)), expected_old)
    assert strict_eq(decode(legacy_blob(value)), expected_old)


def test_v2_is_smaller_for_snapshot_shapes():
    alias = "claude-message:" + HEX64
    assert len(encode(alias)) < len(legacy_text(alias)) // 2
    identity = {
        "components": {
            "cache_read_input_tokens": 227605,
            "input_tokens": 2,
            "model": "claude-opus-5-5",
            "output_tokens": 8111,
        },
        "field_ranks": {
            "cache_read_input_tokens": [1796107576.658, 1],
            "model": [1796107576.658, 1],
        },
        "rank": [1796107576.658, 1, 0],
        "raw_id": alias,
    }
    assert len(encode(identity)) < len(legacy_blob(identity))


_STRING_POOL = [
    "",
    "plain",
    "input_tokens",
    "claude-opus-5-5",
    "model",
    "éclair",
    "\ud800",
    "a" * 63,
    "a" * 64,
    "a" * 65,
    HEX64,
    "claude-message:" + HEX64,
    "codex-counter:" + "0" * 64,
    "brand-new-head:" + "f" * 64,
    "UP:" + "AB" * 32,
    "mix:" + "aB" * 32,
    "x" * 200,
    "with:colon:" + HEX64,
    "suffix-" + HEX64,
]


def _rand_string(rng: random.Random) -> str:
    if rng.random() < 0.7:
        return rng.choice(_STRING_POOL)
    alphabet = "abcXYZ019-:é\ud800🎉"
    return "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 24)))


def _rand_scalar(rng: random.Random):
    choice = rng.randrange(10)
    if choice == 0:
        return None
    if choice == 1:
        return rng.random() < 0.5
    if choice == 2:
        return rng.choice(
            [
                0,
                1,
                -1,
                2**63 - 1,
                -(2**63),
                2**70,
                -(2**100),
                rng.randrange(-(10**6), 10**6),
            ]
        )
    if choice == 3:
        return rng.choice(
            [
                0.0,
                -0.0,
                1.0,
                1.5,
                1e308,
                5e-324,
                float("inf"),
                float("-inf"),
                float("nan"),
                rng.uniform(-1e6, 1e6),
            ]
        )
    if choice == 4:
        bits = rng.getrandbits(64)
        return struct.unpack(">d", bits.to_bytes(8, "big"))[0]
    return _rand_string(rng)


def _rand_value(rng: random.Random, depth: int):
    if depth <= 0 or rng.random() < 0.45:
        return _rand_scalar(rng)
    if rng.random() < 0.5:
        return [_rand_value(rng, depth - 1) for _ in range(rng.randrange(0, 5))]
    result = {}
    for _ in range(rng.randrange(0, 5)):
        result[_rand_string(rng) + f"#{len(result)}"] = _rand_value(rng, depth - 1)
    return result


def test_fuzz_round_trip_seeded_100k_values():
    rng = random.Random(20261210)
    for index in range(100_000):
        value = _rand_value(rng, depth=4)
        decoded = decode(encode(value))
        assert strict_eq(decoded, value), f"index {index}: {value!r} != {decoded!r}"
