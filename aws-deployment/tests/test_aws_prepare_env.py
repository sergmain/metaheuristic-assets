import json
import os
import time

import pytest

from aws_prepare_env import prepare, run
from fakes import FakeCloudFormation, FakeSession, FakeSts

STACK = 'mh-deploy-iam'
TEMPLATE = 'Resources: {}'
FIXED_TIME = time.gmtime(0)


def run_prepare(cf, production, sts=None):
    lines = []
    report, code = prepare(FakeSession(cf, sts), STACK, TEMPLATE, production, lines.append, lambda: FIXED_TIME)
    return report, code, lines


def test_synthetic_reads_and_changes_nothing():
    cf = FakeCloudFormation(status=None)
    report, code, _ = run_prepare(cf, production=False)
    assert code == 0
    assert cf.writes == []
    assert report['mode'] == 'synthetic'
    assert report['changeSetType'] == 'CREATE'
    assert report['template']['resources'] == {'AWS::IAM::Role': ['DeployRole']}
    assert 'outputs' not in report


def test_synthetic_on_an_existing_stack_reports_its_outputs():
    cf = FakeCloudFormation(status='CREATE_COMPLETE')
    report, code, _ = run_prepare(cf, production=False)
    assert code == 0 and cf.writes == []
    assert report['changeSetType'] == 'UPDATE'
    assert report['outputs'] == {'DeployRoleArn': 'arn:aws:iam::111122223333:role/mh-deploy'}


def test_production_creates_executes_and_reports_outputs():
    cf = FakeCloudFormation(status=None, status_after='CREATE_COMPLETE')
    report, code, _ = run_prepare(cf, production=True)
    assert code == 0
    assert [w[0] for w in cf.writes] == ['create_change_set', 'execute_change_set']
    created = cf.writes[0][1]
    assert created['ChangeSetType'] == 'CREATE'
    assert created['Capabilities'] == ['CAPABILITY_NAMED_IAM']
    assert created['ChangeSetName'] == 'mh-deploy-iam-19700101-000000'
    assert report['changes'] == ['Add DeployRole (AWS::IAM::Role)']
    assert report['statusAfter'] == 'CREATE_COMPLETE'
    assert report['outputs']['DeployRoleArn'].endswith(':role/mh-deploy')


def test_production_with_nothing_to_change_deletes_the_empty_change_set():
    cf = FakeCloudFormation(status='UPDATE_COMPLETE', change_set={
        'Status': 'FAILED', 'Changes': [], 'StatusReason': "The submitted information didn't contain changes."})
    report, code, _ = run_prepare(cf, production=True)
    assert code == 0
    assert [w[0] for w in cf.writes] == ['create_change_set', 'delete_change_set']
    assert report['result'] == 'nothing to change'


def test_a_failed_change_set_is_not_executed():
    cf = FakeCloudFormation(status=None, change_set={'Status': 'FAILED', 'Changes': [],
                                                    'StatusReason': 'Template format error'})
    report, code, _ = run_prepare(cf, production=True)
    assert code == 1
    assert [w[0] for w in cf.writes] == ['create_change_set']
    assert 'Template format error' in report['result']


def test_a_stack_that_did_not_complete_is_reported_with_its_failed_events():
    cf = FakeCloudFormation(status=None, status_after='ROLLBACK_COMPLETE', stack_waiter_fails=True,
                            events=[{'LogicalResourceId': 'DeployRole', 'ResourceStatus': 'CREATE_FAILED',
                                     'ResourceStatusReason': 'not authorized'},
                                    {'LogicalResourceId': 'TemplateBucket', 'ResourceStatus': 'CREATE_COMPLETE'}])
    report, code, _ = run_prepare(cf, production=True)
    assert code == 1
    assert report['statusAfter'] == 'ROLLBACK_COMPLETE'
    assert report['failures'] == [{'logicalId': 'DeployRole', 'status': 'CREATE_FAILED', 'reason': 'not authorized'}]


def test_the_root_user_is_refused_before_cloudformation_is_touched():
    cf = FakeCloudFormation(status=None)
    with pytest.raises(ValueError):
        run_prepare(cf, production=True, sts=FakeSts('arn:aws:iam::111122223333:root'))
    assert cf.writes == []


def _task(tmp_path, values, outputs=('prepareReport',)):
    """A task params document as the Processor writes it, with the inputs' files in place."""
    inputs = []
    for i, (name, content) in enumerate(values.items(), start=1):
        var = {'id': i, 'name': name, 'dataType': 'variable', 'empty': content is None}
        if content is not None:
            path = tmp_path / 'variable' / str(i)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        inputs.append(var)
    return {'workingPath': str(tmp_path),
            'metas': [{'stack-name': STACK}, {'variable-for-region': 'region'},
                      {'variable-for-template': 'iamTemplate'}, {'variable-for-production': 'production'},
                      {'variable-for-report': 'prepareReport'}],
            'inputs': inputs,
            'outputs': [{'id': 100 + i, 'name': n} for i, n in enumerate(outputs)]}


def test_run_without_a_handed_over_credential_stops_before_aws(tmp_path):
    task = _task(tmp_path, {'region': 'us-east-1', 'iamTemplate': TEMPLATE, 'production': None})
    with pytest.raises(ValueError) as e:
        run(task, None)
    assert 'api.keyCode' in str(e.value)


def test_run_without_the_report_output_declared_stops_before_aws(tmp_path):
    task = _task(tmp_path, {'region': 'us-east-1', 'iamTemplate': TEMPLATE, 'production': None}, outputs=())
    with pytest.raises(ValueError) as e:
        run(task, bytearray(b'AKIAEXAMPLE:secret'))
    assert 'prepareReport' in str(e.value)


def test_run_writes_the_report_where_the_output_is(tmp_path, monkeypatch):
    cf = FakeCloudFormation(status=None)
    import aws_prepare_env
    monkeypatch.setattr(aws_prepare_env, 'credential_session', lambda raw, region: FakeSession(cf, region_name=region))
    task = _task(tmp_path, {'region': 'eu-west-1', 'iamTemplate': TEMPLATE, 'production': 'false'})
    assert run(task, bytearray(b'AKIAEXAMPLE:secret')) == 0
    report = json.loads((tmp_path / 'artifacts' / '100').read_text(encoding='utf-8'))
    assert report['mode'] == 'synthetic' and report['region'] == 'eu-west-1'
    assert cf.writes == []
