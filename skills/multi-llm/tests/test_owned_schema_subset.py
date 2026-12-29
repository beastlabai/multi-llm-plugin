"""Independent Draft7 oracle and assertion-keyword census for owned schemas."""
import json

import pytest
from hypothesis import given, settings, strategies as st
from jsonschema import Draft7Validator

from utils.schema_validator import SCHEMA_DIR, validate_document

ASSERTIONS = {'type', 'enum', 'const', 'required', 'properties', 'patternProperties',
              'additionalProperties', 'items', 'minItems', 'uniqueItems', 'minLength',
              'minimum', 'maximum', 'pattern', 'allOf', 'anyOf', 'oneOf', 'not',
              'if', 'then', 'else', '$ref'}
ANNOTATIONS = {'$schema', '$id', '$defs', 'definitions', 'title', 'description',
               'default', 'examples', 'format', '$comment'}
MAPS = {'properties', 'patternProperties', '$defs', 'definitions'}


def keywords(schema):
    if isinstance(schema, bool):
        return set()
    found = set(schema)
    for key, value in schema.items():
        if key in MAPS:
            for sub in value.values():
                found |= keywords(sub)
        elif key in ('items', 'additionalProperties', 'not', 'if', 'then', 'else') and isinstance(value, (dict, bool)):
            found |= keywords(value)
        elif key in ('allOf', 'anyOf', 'oneOf'):
            for sub in value:
                found |= keywords(sub)
    return found


def test_owned_subset_has_no_silently_unsupported_assertion():
    for name in ('state_file', 'subagent_tasks', 'human_decision_verdicts', 'generated_tasks'):
        schema = json.loads((SCHEMA_DIR / f'{name}.schema.json').read_text())
        assert not keywords(schema) - ASSERTIONS - ANNOTATIONS, f'{name}: extend validate_document and its Draft7 differential cases before using another keyword'


CASES = [
    ({'type': 'integer'}, [True, 1, 1.0, 1.5, '1']),
    ({'enum': [1]}, [True, 1, 1.0, None]),
    ({'const': {'x': [1]}}, [{'x': [True]}, {'x': [1.0]}]),
    ({'type': ['null', 'string'], 'minLength': 2, 'pattern': '^a'}, [None, '', 'ab', 'ba']),
    ({'minimum': 1, 'maximum': 3}, [0, 1, 2.5, 4, True]),
    ({'items': {'type': 'number'}, 'minItems': 1, 'uniqueItems': True}, [[], [1, 1.0], [True, 1], [2, 3]]),
    ({'required': ['x'], 'properties': {'x': {'type': 'number'}}, 'patternProperties': {'^x': {'minimum': 2}, 'x$': {'maximum': 4}}, 'additionalProperties': False}, [{}, {'x': 1}, {'x': 3}, {'x': 5}, {'x': 3, 'y': 2}]),
    ({'patternProperties': {'^x': {'type': 'string'}}, 'additionalProperties': {'type': 'integer'}}, [{'x': 1}, {'x': 'a', 'y': 2}, {'y': False}]),
    ({'allOf': [{'type': 'number'}, {'not': {'const': 2}}]}, [1, 2, '1']),
    ({'anyOf': [{'type': 'integer'}, {'const': None}]}, [1, None, 'x']),
    ({'oneOf': [{'minimum': 1}, {'maximum': 3}]}, [0, 2, 4]),
    ({'if': {'type': 'string'}, 'then': {'pattern': '^a'}, 'else': {'type': 'null'}}, ['a', 'b', 1, None]),
    ({'$defs': {'item': {'type': 'integer'}}, '$ref': '#/$defs/item'}, [1, True, '1']),
    ({'type': 'string', 'format': 'date-time'}, ['not a timestamp', 1]),
]


@pytest.mark.parametrize('schema,values', CASES)
def test_assertion_subset_agrees_with_draft7(schema, values):
    for value in values:
        assert bool(validate_document(value, schema)) == bool(list(Draft7Validator(schema).iter_errors(value))), (schema, value)


JSON_VALUES = st.recursive(st.none() | st.booleans() | st.integers() | st.text(max_size=12),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4), max_leaves=12)


@given(JSON_VALUES)
@settings(max_examples=80, deadline=None)
def test_state_map_differential(value):
    schema = json.loads((SCHEMA_DIR / 'state_file.schema.json').read_text())
    for name in ('task_status', 'phases_completed', 'phases_skipped', 'metrics_progress', 'task_decision_facts'):
        sub = schema['properties'][name]
        assert bool(validate_document(value, sub, root=schema)) == bool(list(Draft7Validator({**schema, **sub, 'required': sub.get('required', [])}).iter_errors(value)))
