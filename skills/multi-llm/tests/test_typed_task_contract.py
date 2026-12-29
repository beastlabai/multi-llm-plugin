import json
from dataclasses import FrozenInstanceError
from typing import get_args

import pytest

from utils import subagent_tasks, task_types, write_verdict
from utils.schema_validator import load_schema
from utils.task_outcome import TaskOutcome


def test_vocabularies_match_schema_and_runtime_owner():
    schema = load_schema('subagent_tasks.schema.json')
    assert set(schema['$defs']['kind']['enum']) == set(task_types.READ_KINDS + task_types.WRITE_KINDS)
    assert subagent_tasks.READ_KINDS == task_types.READ_KINDS
    assert subagent_tasks.WRITE_KINDS == task_types.WRITE_KINDS
    state = load_schema('state_file.schema.json')
    assert set(state['properties']['task_status']['additionalProperties']['enum']) == set(task_types.TASK_STATUSES)
    props = schema['$defs']['task']['properties']
    assert set(props['executor_role']['enum']) == set(get_args(task_types.ExecutorRole))
    assert set(props['context_mode']['enum']) == set(get_args(task_types.ContextMode))


@pytest.mark.parametrize('write', [False, True])
def test_validated_task_roundtrip_and_constructor_overwrite_rejected(write):
    args = dict(task_id='T001', prompt='Do the work', inputs={'plan_sha256': 'plan'})
    if write:
        build = subagent_tasks.make_write_task
        args.update(kind='implement', batch_index=1, prior_changes_id='T001', declared_files=['a.py'])
    else:
        build = subagent_tasks.make_task
        args.update(kind='salvage', output_name='T001.json', extra={'suggestion_id': 'S1'})
        args['inputs']['salvage_request_sha256'] = 'request'
    document = build(**args)
    decoded = task_types.decode_task(json.loads(json.dumps(document)))
    assert dict(decoded.document) == document
    assert isinstance(decoded, task_types.WriteTask if write else task_types.ReadTask)
    with pytest.raises(subagent_tasks.TaskFileError, match='extra cannot replace'):
        build(**{**args, 'extra': {**args.get('extra', {}), 'task_id': 'T999'}})
    malformed = {**document, 'kind': 'typo'}
    with pytest.raises(ValueError):
        task_types.decode_task(malformed)


def test_every_write_variant_derives_existing_verdict_status_with_evidence():
    evidence = task_types.WriteEvidence(files_touched=('a.py',), expected_ids=('T001',), verified=True)
    for rule, (outcome, status) in write_verdict.OUTCOMES.items():
        record = task_types.ClassifiedWrite(rule=rule, evidence=evidence)
        assert record.status == status
        with pytest.raises(FrozenInstanceError):
            record.write_outcome = 'no-op'
        actual = TaskOutcome(task_id='T001', kind='implement', status='pending', runner='stub')
        actual.record_write(record)
        assert (actual.status, actual.write_outcome) == (status, outcome)
        assert actual.files_touched == ['a.py']
