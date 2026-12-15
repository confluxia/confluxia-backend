import json
from pathlib import Path

from eth_abi import decode
from eth_abi.exceptions import DecodingError
from eth_utils import keccak

SIGNATURES = {}
for signature, (kind, fields) in json.loads(Path(__file__).with_name("signatures.json").read_text()).items():
    name, args = signature[:-1].split("(")
    key = keccak(text=signature)[:4 if kind == "function" else 32]
    SIGNATURES[key] = name, list(zip(args.split(",") if args else [], fields, strict=True))


def as_json(value):
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, tuple):
        return [as_json(v) for v in value]
    if type(value) is int:
        return str(value)
    return value


def unpack(key, data, topics=()):
    if key not in SIGNATURES:
        return None, None
    name, fields = SIGNATURES[key]
    try:
        regular = iter(decode([t for t, (_, indexed) in fields if not indexed], data))
        indexed_data = iter(topics)
        values = {}
        for i, (typ, (label, indexed)) in enumerate(fields):
            value = decode([typ], bytes(next(indexed_data)))[0] if indexed else next(regular)
            values[label or str(i)] = as_json(value)
        return name, json.dumps(values)
    except (DecodingError, StopIteration, OverflowError, ValueError):
        # Even invalid calldata can be mined as a reverted transaction.
        return name, None
