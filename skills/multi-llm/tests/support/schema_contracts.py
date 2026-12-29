"""Independent, local-only Draft7 oracle; formats are annotations."""
import json
from pathlib import Path

from jsonschema import Draft7Validator
from referencing import Registry, Resource

SCHEMAS = Path(__file__).resolve().parents[2] / 'schemas'


def validator(name, fragment=''):
    loaded = {p.name: json.loads(p.read_text(encoding='utf-8')) for p in SCHEMAS.glob('*.schema.json')}
    for document in loaded.values():
        Draft7Validator.check_schema(document)
    # No retrieval callback: a reference not in this registry fails closed.
    registry = Registry().with_resources((name, Resource.from_contents(doc)) for name, doc in loaded.items())
    return Draft7Validator({'$ref': name + fragment}, registry=registry)


def errors(name, document, fragment=''):
    # Exercise the actual JSON boundary, never stringify unsupported values.
    document = json.loads(json.dumps(document, allow_nan=False))
    return list(validator(name, fragment).iter_errors(document))
