import json

import pytest
from botocore.exceptions import ClientError

from aws_credential import assume_role_session
from aws_shutdown import classify_tag_hits, execute_step, run
from fakes_shutdown import CFN_ROLE, Account, AccountSession

DEP = 'dev'
DB_TEMPLATE = """
Resources:
  DbKey:
    Type: AWS::KMS::Key
    DeletionPolicy: Retain
  Cluster:
    Type: AWS::RDS::DBCluster
    DeletionPolicy: Snapshot
    Properties:
      StorageEncrypted: true
      KmsKeyId: !GetAtt DbKey.Arn
  Writer:
    Type: AWS::RDS::DBInstance
    DeletionPolicy: Delete
"""
SERVICE_TEMPLATE = """
Resources:
  DispatcherLogs:
    Type: AWS::Logs::LogGroup
    DeletionPolicy: Retain
  Service:
    Type: AWS::ECS::Service
"""


def deployed_account():
    a = Account()
    a.add_stack('mhdg-rg-dev-storage', template='Resources:\n  Evidence:\n    Type: AWS::S3::Bucket\n'
                                                 '    DeletionPolicy: Retain\n',
                resources={'Evidence': 'mhdg-rg-dev-111122223333-us-west-1'})
    a.add_stack('mhdg-rg-dev-network')
    a.add_stack('mhdg-rg-dev-database', template=DB_TEMPLATE, parameters={'DeletionProtection': 'true',
                                                                          'BackupRetentionDays': '14'},
                resources={'DbKey': 'key-1', 'Cluster': 'mhdg-rg-dev-cluster', 'Writer': 'writer-1'})
    a.add_stack('mhdg-rg-dev-service', template=SERVICE_TEMPLATE,
                resources={'DispatcherLogs': '/mhdg-rg/dev/dispatcher', 'Service': 'svc'})
    a.add_stack('mhdg-rg-dev-ui', outputs={'UiBucketName': 'mhdg-rg-dev-ui-111122223333-us-west-1'})
    a.buckets['mhdg-rg-dev-ui-111122223333-us-west-1'] = [{'Key': 'index.html', 'VersionId': 'v1'},
                                                         {'Key': 'main.js', 'VersionId': 'v2'}]
    return a


def step(account, name, production, stack=None, plan=None):
    lines = []
    ctx = {'deployment': DEP, 'cfnRoleArn': CFN_ROLE, 'stack': stack, 'plan': plan, 'log': lines.append}
    return execute_step(name, AccountSession(account), ctx, production)


def shut_down(account, production):
    plan, _ = step(account, 'plan', production)
    reports = [step(account, 'empty-ui-bucket', production),
               step(account, 'delete-stack', production, 'ui'),
               step(account, 'delete-stack', production, 'service'),
               step(account, 'db-protection-off', production),
               step(account, 'delete-stack', production, 'database'),
               step(account, 'delete-stack', production, 'network')]
    return plan, reports, step(account, 'verify', production, plan=json.loads(json.dumps(plan)))


# --- an account with nothing deployed: the first real run ---------------------------------------------------------

def test_an_empty_account_has_nothing_to_shut_down_and_every_step_skips():
    a = Account()
    plan, reports, (verify, code) = shut_down(a, production=True)
    assert plan['result'] == 'nothing to shut down - no stack of the deployment exists'
    assert all(c == 0 and r['result'].startswith('skip') for r, c in reports)
    assert code == 0 and verify['result'].startswith('clean')
    assert a.writes == []


# --- plan -----------------------------------------------------------------------------------------------------------

def test_the_plan_reads_what_each_template_leaves_behind():
    plan, code = step(deployed_account(), 'plan', production=False)
    by_suffix = {s['suffix']: s for s in plan['stacks']}
    assert code == 0
    assert by_suffix['storage']['action'].startswith('keep')
    assert [(k['logicalId'], k['policy'], k['physicalId']) for k in by_suffix['database']['kept']] == [
        ('Cluster', 'Snapshot', 'mhdg-rg-dev-cluster'), ('DbKey', 'Retain', 'key-1')]
    assert plan['uiBucket'] == {'bucket': 'mhdg-rg-dev-ui-111122223333-us-west-1', 'objectVersions': 2}
    assert plan['deletionProtection'] == 'true'
    assert plan['caller'].endswith('assumed-role/mh-deploy/mh-shutdown-test')


# --- synthetic over a deployed account ------------------------------------------------------------------------------

def test_synthetic_changes_nothing_and_says_what_it_would_do():
    a = deployed_account()
    _, reports, (verify, code) = shut_down(a, production=False)
    assert a.writes == []
    assert reports[0][0]['result'] == 'synthetic - would delete 2 object version(s)'
    assert reports[1][0]['result'] == 'synthetic - would delete'
    assert reports[3][0]['result'] == 'synthetic - would update DeletionProtection true -> false'
    assert code == 0 and verify['result'].startswith('synthetic - still present')


# --- production -----------------------------------------------------------------------------------------------------

def test_production_deletes_in_order_through_the_service_role_and_verifies_clean():
    a = deployed_account()
    a.kms_keys['key-1'] = 'Enabled'
    a.log_groups.add('/mhdg-rg/dev/dispatcher')
    a.snapshots['mhdg-rg-dev-cluster'] = ['mhdg-rg-dev-cluster-final']
    a.tagged = [
        {'arn': 'arn:aws:s3:::mhdg-rg-dev-111122223333-us-west-1',
         'tags': {'Deployment': DEP, 'aws:cloudformation:stack-name': 'mhdg-rg-dev-storage',
                  'aws:cloudformation:logical-id': 'Evidence'}},
        {'arn': 'arn:aws:kms:us-west-1:111122223333:key/key-1',
         'tags': {'Deployment': DEP, 'aws:cloudformation:stack-name': 'mhdg-rg-dev-database',
                  'aws:cloudformation:logical-id': 'DbKey'}}]
    _, reports, (verify, code) = shut_down(a, production=True)

    assert all(c == 0 for _, c in reports), [r['result'] for r, _ in reports]
    assert a.buckets['mhdg-rg-dev-ui-111122223333-us-west-1'] == []
    deletes = [w for w in a.writes if w[0] == 'delete_stack']
    assert [w[1] for w in deletes] == ['mhdg-rg-dev-ui', 'mhdg-rg-dev-service', 'mhdg-rg-dev-database',
                                       'mhdg-rg-dev-network']
    assert all(w[2] == CFN_ROLE for w in deletes)
    update = next(w[1] for w in a.writes if w[0] == 'update_stack')
    assert update['RoleARN'] == CFN_ROLE and update['UsePreviousTemplate'] is True
    assert {'ParameterKey': 'BackupRetentionDays', 'UsePreviousValue': True} in update['Parameters']
    assert {'ParameterKey': 'DeletionProtection', 'ParameterValue': 'false'} in update['Parameters']

    assert code == 0, verify['result']
    database = next(s for s in verify['stacks'] if s['name'] == 'mhdg-rg-dev-database')
    assert database['unexpectedSkips'] == []
    assert {k['logicalId']: k['state'] for k in database['leftovers']} == {
        'Cluster': '1 snapshot(s): mhdg-rg-dev-cluster-final', 'DbKey': 'exists, Enabled'}
    assert verify['tagged']['kept'] and verify['tagged']['expected'] and not verify['tagged']['unexpected']


def test_a_repeated_production_run_skips_everything_already_done():
    a = deployed_account()
    shut_down(a, production=True)
    writes = len(a.writes)
    _, reports, (verify, code) = shut_down(a, production=True)
    assert len(a.writes) == writes
    assert all(r['result'].startswith('skip') for r, _ in reports)


def test_an_unexpected_tagged_resource_fails_verify_in_production():
    a = deployed_account()
    a.tagged = [{'arn': 'arn:aws:ec2:us-west-1:111122223333:security-group/sg-1',
                 'tags': {'Deployment': DEP, 'aws:cloudformation:stack-name': 'mhdg-rg-dev-network',
                          'aws:cloudformation:logical-id': 'LoadBalancerSg'}}]
    _, _, (verify, code) = shut_down(a, production=True)
    assert code == 1 and verify['result'].startswith('NOT clean')


def test_a_stack_busy_with_an_update_is_not_deleted():
    a = Account()
    a.add_stack('mhdg-rg-dev-ui', status='UPDATE_IN_PROGRESS')
    report, code = step(a, 'delete-stack', True, 'ui')
    assert code == 1 and a.writes == []
    assert report['result'] == 'stop - the stack is UPDATE_IN_PROGRESS'


def test_a_deletion_in_progress_is_waited_for_not_repeated():
    a = Account()
    a.add_stack('mhdg-rg-dev-ui', status='DELETE_IN_PROGRESS')
    report, code = step(a, 'delete-stack', True, 'ui')
    assert code == 0 and report['result'] == 'deleted'
    assert a.writes == []


def test_delete_stack_refuses_a_stack_outside_the_deletion_order():
    with pytest.raises(ValueError):
        step(Account(), 'delete-stack', True, 'storage')


# --- pure parts and the boundary ------------------------------------------------------------------------------------

def test_tag_hits_are_kept_expected_or_unexpected():
    hits = [{'arn': 'a', 'tags': {'aws:cloudformation:stack-name': 's-storage', 'aws:cloudformation:logical-id': 'X'}},
            {'arn': 'b', 'tags': {'aws:cloudformation:stack-name': 's-db', 'aws:cloudformation:logical-id': 'Key'}},
            {'arn': 'c', 'tags': {}}]
    out = classify_tag_hits(hits, 's-storage', {('s-db', 'Key')})
    assert out == {'kept': ['a'], 'expected': ['b'], 'unexpected': [{'arn': 'c', 'stack': None, 'logicalId': None}]}


def test_assumed_role_credentials_make_the_session():
    class Sts:
        def assume_role(self, **kwargs):
            assert kwargs == {'RoleArn': 'arn:role', 'RoleSessionName': 'mh-shutdown-plan', 'DurationSeconds': 3600}
            return {'Credentials': {'AccessKeyId': 'ASIA1', 'SecretAccessKey': 's', 'SessionToken': 't'}}

    class Base:
        region_name = 'us-west-1'

        def client(self, name):
            return Sts()

    made = {}
    assume_role_session(Base(), 'arn:role', 'mh-shutdown-plan', 3600, lambda **kw: made.update(kw) or 'session')
    assert made == {'aws_access_key_id': 'ASIA1', 'aws_secret_access_key': 's', 'aws_session_token': 't',
                    'region_name': 'us-west-1'}


def _task(tmp_path, values, metas):
    inputs = []
    for i, (name, content) in enumerate(values.items(), start=1):
        if content is not None:
            path = tmp_path / 'variable' / str(i)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        inputs.append({'id': i, 'name': name, 'dataType': 'variable', 'empty': content is None})
    bindings = [{'variable-for-' + k: k} for k in ('region', 'deployment', 'deploy-role-arn', 'cfn-role-arn',
                                                   'production', 'plan', 'report')]
    return {'workingPath': str(tmp_path), 'metas': metas + bindings, 'inputs': inputs,
            'outputs': [{'id': 100, 'name': 'report'}]}


VALUES = {'region': 'us-west-1', 'deployment': 'dev', 'deploy-role-arn': 'arn:role', 'cfn-role-arn': CFN_ROLE,
          'production': None}


def test_run_refuses_a_deployment_name_that_is_not_a_stack_name_part(tmp_path):
    task = _task(tmp_path, dict(VALUES, deployment='Dev Prod'), [{'step': 'plan'}])
    with pytest.raises(ValueError):
        run(task, bytearray(b'AKIA:secret'))


def test_run_without_a_credential_stops_before_aws(tmp_path):
    with pytest.raises(ValueError) as e:
        run(_task(tmp_path, VALUES, [{'step': 'plan'}]), None)
    assert 'api.keyCode' in str(e.value)


def test_verify_without_its_plan_input_stops_before_aws(tmp_path):
    with pytest.raises(ValueError) as e:
        run(_task(tmp_path, dict(VALUES, plan=None), [{'step': 'verify'}]), bytearray(b'AKIA:secret'))
    assert 'plan' in str(e.value)


# --- on-failure = collect (aws-shutdown-1.3, aws-shutdown-zero-spend-1.1) --------------------------------------------

CREDENTIAL = b'AKIA:secret'
PROD = dict(VALUES, production='true')


def _report(tmp_path):
    return json.loads((tmp_path / 'artifacts' / '100').read_text(encoding='utf-8'))


def _busy_ui():
    a = Account()
    a.add_stack('mhdg-rg-dev-ui', status='UPDATE_IN_PROGRESS')
    return a


def _denied(*args):
    raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'not authorized to perform sts:AssumeRole'}},
                      'AssumeRole')


def test_without_on_failure_a_failed_step_exits_1_as_before(tmp_path):
    a = _busy_ui()
    task = _task(tmp_path, PROD, [{'step': 'delete-stack'}, {'stack': 'ui'}])
    assert run(task, bytearray(CREDENTIAL), lambda *args: AccountSession(a)) == 1
    assert 'failed' not in _report(tmp_path)


def test_collect_records_a_failed_step_in_its_report_and_exits_0(tmp_path):
    a = _busy_ui()
    task = _task(tmp_path, PROD, [{'step': 'delete-stack'}, {'stack': 'ui'}, {'on-failure': 'collect'}])
    assert run(task, bytearray(CREDENTIAL), lambda *args: AccountSession(a)) == 0
    report = _report(tmp_path)
    assert report['failed'] is True and report['result'] == 'stop - the stack is UPDATE_IN_PROGRESS'
    assert a.writes == []


def test_collect_records_an_error_raised_while_the_step_runs(tmp_path):
    task = _task(tmp_path, VALUES, [{'step': 'delete-stack'}, {'stack': 'single'}, {'on-failure': 'collect'}])
    assert run(task, bytearray(CREDENTIAL), _denied) == 0
    report = _report(tmp_path)
    assert report['failed'] is True and report['stack'] == 'mhdg-rg-dev-single' and report['mode'] == 'synthetic'
    assert report['result'].startswith('FAILED: ClientError: An error occurred (AccessDenied)')


def test_without_on_failure_an_error_raised_while_the_step_runs_propagates(tmp_path):
    with pytest.raises(ClientError):
        run(_task(tmp_path, VALUES, [{'step': 'plan'}]), bytearray(CREDENTIAL), _denied)


def test_collect_turns_a_failed_plan_input_into_a_failed_report_not_a_stop(tmp_path):
    failed_plan = json.dumps({'step': 'plan', 'failed': True, 'result': 'FAILED: ClientError: denied'})
    task = _task(tmp_path, dict(VALUES, plan=failed_plan), [{'step': 'verify'}, {'on-failure': 'collect'}])
    assert run(task, bytearray(CREDENTIAL), lambda *args: AccountSession(Account())) == 0
    report = _report(tmp_path)
    assert report['failed'] is True and "the plan step's report" in report['result']


def test_on_failure_is_collect_or_absent(tmp_path):
    with pytest.raises(ValueError) as e:
        run(_task(tmp_path, VALUES, [{'step': 'plan'}, {'on-failure': 'ignore'}]), bytearray(CREDENTIAL))
    assert 'on-failure' in str(e.value)
