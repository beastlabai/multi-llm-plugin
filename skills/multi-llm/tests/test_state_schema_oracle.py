"""Current writers, historical input and intentionally corrupt input differ."""
import copy
import json
from pathlib import Path

import pytest
from tests.support.schema_contracts import errors, validator
from utils.state_manager import StateManager
from utils.schema_validator import validate_state_file


@pytest.fixture
def written(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n")
    manager = StateManager(plan)
    manager.save()
    return json.loads(manager.state_file.read_text())


@pytest.mark.parametrize('key,value', [
    ('task_status', {'T1': 42}), ('phases_completed', {'implement': []}),
    ('phases_started', {'implement': True}), ('phases_skipped', {'implement': 'skip'}),
    ('human_task_decisions', {'T1': 'maybe'}), ('implement_task_depends_on', {'T1': 'T2'}),
    ('metrics_progress', {'implement': {'total_batches': True}}),
    ('metrics', {'implement': [{'label': 'T1', 'timestamp': 'legacy', 'token_count': True}]}),
    ('processed_implement', {'T1': {'status': 'typo', 'timestamp': 'legacy'}}),
])
def test_nested_corruptions_are_rejected_by_independent_oracle(written, key, value):
    written[key] = value
    assert errors('state_file.schema.json', written)


def test_legacy_validator_gap_is_explicit(written):
    written['task_status'] = {'T1': 42}
    assert validate_state_file(written) == (True, [])
    assert errors('state_file.schema.json', written)


def test_formats_are_annotations_and_extensions_survive(written):
    written['created_at'] = 'historical-local-stamp'
    written['extension'] = {'unknown': [True]}
    assert errors('state_file.schema.json', written) == []


def test_reference_resolution_has_no_network():
    import jsonschema
    from referencing.exceptions import Unresolvable
    with pytest.raises(Exception, match='Unresolvable'):
        jsonschema.Draft7Validator({'$ref': 'https://invalid.example/missing'},
                                  registry=validator('state_file.schema.json')._registry).is_valid({})
