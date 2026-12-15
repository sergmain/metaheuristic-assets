import pytest

from botocore.exceptions import ClientError

from aws_deploy import (EcsDiagnostics, deploy_parameters, step_deploy_stack, step_http_check, step_upload_artifact,
                        template_source)
from cfn_stack import execute_change_set
from fakes import FakeCloudFormation, FakeSession

LOG = []


def ctx(**kw):
    base = {'deployment': 'dev', 'cfnRoleArn': 'arn:role/mh-cfn', 'stack': 'smoke', 'log': LOG.append}
    base.update(kw)
    return base


def test_parameters_take_the_artifact_and_the_deployment():
    params = deploy_parameters(ctx(parameters={'SpringProfiles': 'dispatcher,h2'},
                                   artifact={'bucket': 'b', 'key': 'artifacts/mh.jar'},
                                   parametersFromArtifact='JarBucket, JarKey'))
    assert params == {'Deployment': 'dev', 'SpringProfiles': 'dispatcher,h2', 'JarBucket': 'b',
                      'JarKey': 'artifacts/mh.jar'}


def test_parameters_from_artifact_need_the_upload_report():
    with pytest.raises(ValueError):
        deploy_parameters(ctx(parametersFromArtifact='JarBucket,JarKey'))


class FakeS3:
    def __init__(self, objects=None):
        self.objects = objects or {}
        self.uploads = []

    def get_paginator(self, name):
        objects = self.objects

        class P:
            def paginate(self, Bucket, Prefix):
                return [{'Contents': [{'Key': k} for k in objects if k.startswith(Prefix)]}]
        return P()

    def head_object(self, Bucket, Key):
        return {'Metadata': self.objects[Key]}

    def upload_file(self, path, bucket, key, ExtraArgs):
        self.uploads.append((path, bucket, key, ExtraArgs))
        self.objects[key] = ExtraArgs['Metadata']


class Session:
    def __init__(self, s3):
        self.s3 = s3

    def client(self, name):
        return self.s3


def test_upload_skips_an_object_with_the_same_sha256_and_uploads_otherwise(tmp_path):
    jar = tmp_path / 'mh.jar'
    jar.write_bytes(b'jar bytes')
    s3 = FakeS3()
    c = ctx(artifactPath=str(jar), templateBucket='b', artifactPrefix='artifacts/')
    report, code = step_upload_artifact(Session(s3), c, production=True)
    assert code == 0 and report['result'] == 'uploaded to s3://b/artifacts/mh.jar'
    report, code = step_upload_artifact(Session(s3), c, production=True)
    assert code == 0 and report['result'].startswith('skip') and len(s3.uploads) == 1


def test_synthetic_upload_writes_nothing(tmp_path):
    jar = tmp_path / 'mh.jar'
    jar.write_bytes(b'jar bytes')
    s3 = FakeS3()
    report, _ = step_upload_artifact(Session(s3), ctx(artifactPath=str(jar), templateBucket='b'), production=False)
    assert report['result'].startswith('synthetic') and s3.uploads == []


def test_http_check_waits_for_200():
    answers = iter([(None, 'connection refused'), (503, 'Service Unavailable'), (200, 'test-index')])
    report, code = step_http_check(None, ctx(deployReport={'outputs': {'Url': 'http://alb/test-index'}},
                                             urlOutput='Url'), True, get=lambda url: next(answers),
                                   sleep=lambda s: None)
    assert code == 0 and report['tries'] == 3 and report['result'].startswith('200 from http://alb/test-index')


def test_http_check_fails_when_200_never_comes():
    report, code = step_http_check(None, ctx(deployReport={'outputs': {'Url': 'http://alb/test-index'}},
                                             urlOutput='Url', waitSeconds=-1), True,
                                   get=lambda url: (403, 'Forbidden'), sleep=lambda s: None)
    assert code == 1 and report['result'] == 'NO 200 - last answer 403 (Forbidden)'


def test_the_auto_cidr_parameter_is_this_box_ip_as_slash_32():
    params = deploy_parameters(ctx(autoCidrParameter='AllowedCidr'), own_ip=lambda: '203.0.113.7')
    assert params == {'Deployment': 'dev', 'AllowedCidr': '203.0.113.7/32'}


def test_http_check_finds_the_task_ip_through_its_security_group():
    found = iter([[], ['198.51.100.9']])
    seen = []

    def get(url):
        seen.append(url)
        return 200, 'test-index'

    report, code = step_http_check(None, ctx(deployReport={'outputs': {'CheckUrlTemplate': 'http://{ip}:8080/test-index',
                                                                     'TaskSecurityGroupId': 'sg-1'}},
                                             urlOutput='CheckUrlTemplate', ipFromOutput='TaskSecurityGroupId'),
                                   True, get=get, sleep=lambda s: None, ips=lambda session, sg: next(found))
    assert code == 0 and seen == ['http://198.51.100.9:8080/test-index'] and report['tries'] == 2


TEMPLATE = 'AWSTemplateFormatVersion: "2010-09-09"\nResources: {}\n'


def test_a_template_input_naming_a_file_is_read_and_its_path_kept(tmp_path):
    template_file = tmp_path / '10-mh-single.yaml'
    template_file.write_text(TEMPLATE, encoding='utf-8')
    assert template_source(str(template_file) + '\n') == (TEMPLATE, str(template_file))


def test_a_template_input_holding_the_text_is_used_as_it_is():
    assert template_source(TEMPLATE) == (TEMPLATE, None)


def test_a_template_input_naming_a_missing_template_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match='does not exist on this box'):
        template_source(str(tmp_path / 'absent' / '10-mh-single.yaml'))


def test_the_deploy_report_names_the_template_file_and_changes_nothing_when_synthetic(tmp_path):
    template_file = tmp_path / '10-mh-single.yaml'
    template_file.write_text(TEMPLATE, encoding='utf-8')
    template, path = template_source(str(template_file))
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single')
    report, code = step_deploy_stack(FakeSession(cf), ctx(stack='single', template=template, templateFile=path),
                                     production=False)
    assert code == 0 and report['templateFile'] == str(template_file)
    assert report['result'] == 'synthetic - would create mhdg-rg-dev-single' and cf.writes == []


FAILED_SERVICE = {'LogicalResourceId': 'Service', 'ResourceStatus': 'CREATE_FAILED',
                  'ResourceStatusReason': 'ECS Deployment Circuit Breaker was triggered'}
DELETED_VPC = {'LogicalResourceId': 'Vpc', 'ResourceStatus': 'DELETE_COMPLETE', 'ResourceStatusReason': None}


def test_a_rolled_back_stack_reports_why_its_create_failed_before_it_is_replaced():
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single', status='ROLLBACK_COMPLETE',
                            events=[DELETED_VPC, FAILED_SERVICE])
    log = []
    report, code = step_deploy_stack(FakeSession(cf), ctx(stack='single', template=TEMPLATE, log=log.append),
                                     production=False)
    assert code == 0 and cf.writes == []
    assert report['previousFailures'] == [{'logicalId': 'Service', 'status': 'CREATE_FAILED',
                                           'reason': 'ECS Deployment Circuit Breaker was triggered'}]
    assert any('Service' in line and 'Circuit Breaker' in line for line in log)


def test_a_create_that_fails_writes_its_failed_events_to_the_console():
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single', status_after='ROLLBACK_COMPLETE', stack_waiter_fails=True,
                            events=[DELETED_VPC, FAILED_SERVICE])
    log = []
    report, code = step_deploy_stack(FakeSession(cf), ctx(stack='single', template=TEMPLATE, log=log.append),
                                     production=True)
    assert code == 1 and report['statusAfter'] == 'ROLLBACK_COMPLETE'
    assert [f['logicalId'] for f in report['failures']] == ['Service']
    assert any('Service' in line and 'Circuit Breaker' in line for line in log)


class SteppingCloudFormation(FakeCloudFormation):
    """Reports the next status of `statuses` at every status read after the change set was executed."""

    def __init__(self, statuses, **kw):
        super().__init__(**kw)
        self.statuses = list(statuses)

    def get_paginator(self, name):
        if self.statuses and any(w[0] == 'execute_change_set' for w in self.writes):
            self.status = self.statuses.pop(0)
        return super().get_paginator(name)


def test_a_stack_wait_with_an_observer_calls_it_every_round_until_the_stack_ends():
    cf = SteppingCloudFormation(['CREATE_IN_PROGRESS', 'CREATE_IN_PROGRESS', 'ROLLBACK_IN_PROGRESS', 'ROLLBACK_COMPLETE'],
                                stack_name='s', events=[FAILED_SERVICE])
    rounds, sleeps = [], []
    ok, after, failures = execute_change_set(cf, 's', 'cs', 'CREATE', {'Delay': 15, 'MaxAttempts': 10},
                                             observe=lambda: rounds.append(1), sleep=sleeps.append)
    assert not ok and after == 'ROLLBACK_COMPLETE' and [f['logicalId'] for f in failures] == ['Service']
    assert len(rounds) == 4 and sleeps == [15, 15, 15]


def test_a_stack_wait_with_an_observer_ends_ok_on_the_complete_status():
    cf = SteppingCloudFormation(['UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS', 'UPDATE_COMPLETE'],
                                stack_name='s', status='CREATE_COMPLETE')
    ok, after, failures = execute_change_set(cf, 's', 'cs', 'UPDATE', {'Delay': 15, 'MaxAttempts': 10},
                                             observe=lambda: None, sleep=lambda s: None)
    assert ok and after == 'UPDATE_COMPLETE' and failures == []


SERVICE_ARN = 'arn:aws:ecs:us-west-1:111122223333:service/mhdg-rg-dev-single/mh'
STACK_RESOURCES = [{'LogicalResourceId': 'Service', 'ResourceType': 'AWS::ECS::Service', 'PhysicalResourceId': SERVICE_ARN},
                   {'LogicalResourceId': 'LogGroup', 'ResourceType': 'AWS::Logs::LogGroup',
                    'PhysicalResourceId': '/mhdg-rg/dev/single'}]
STOPPED_TASK = {'taskArn': 'arn:aws:ecs:us-west-1:111122223333:task/mhdg-rg-dev-single/abc123', 'lastStatus': 'STOPPED',
                'stopCode': 'EssentialContainerExited', 'stoppedReason': 'Essential container in task exited',
                'containers': [{'name': 'fetch-jar', 'exitCode': 0}, {'name': 'mh', 'exitCode': 1}]}
STOPPING_TASK = {'taskArn': 'arn:aws:ecs:us-west-1:111122223333:task/mhdg-rg-dev-single/def456',
                 'lastStatus': 'DEPROVISIONING', 'stoppedReason': 'Essential container in task exited', 'containers': []}


class FakeEcs:
    def __init__(self, tasks=(), error=None):
        self.tasks = list(tasks)
        self.error = error
        self.calls = []

    def list_tasks(self, **kwargs):
        self.calls.append(('list_tasks', kwargs))
        if self.error:
            raise self.error
        return {'taskArns': [t['taskArn'] for t in self.tasks]}

    def describe_tasks(self, cluster, tasks):
        self.calls.append(('describe_tasks', cluster, tasks))
        return {'tasks': [t for t in self.tasks if t['taskArn'] in tasks]}


class FakeLogs:
    def describe_log_streams(self, **kwargs):
        return {'logStreams': [{'logStreamName': 'mh/mh/abc123'}, {'logStreamName': 'fetch-jar/fetch-jar/abc123'},
                               {'logStreamName': 'mh/mh/zzz999'}]}

    def get_log_events(self, logGroupName, logStreamName, **kwargs):
        if logStreamName == 'mh/mh/abc123':
            return {'events': [{'message': 'Starting MetaheuristicApplication'},
                               {'message': 'APPLICATION FAILED TO START\n'}]}
        return {'events': [{'message': 'download: s3://b/k to app/mh.jar'}]}


class DiagSession:
    def __init__(self, ecs, logs=None):
        self.clients = {'ecs': ecs, 'logs': logs or FakeLogs()}

    def client(self, name):
        return self.clients[name]


def test_stopped_tasks_of_the_stack_service_are_recorded_once_with_their_reason_and_log_tail():
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single', resources=STACK_RESOURCES)
    ecs = FakeEcs([STOPPED_TASK, STOPPING_TASK])
    log = []
    diagnostics = EcsDiagnostics(DiagSession(ecs), cf, 'mhdg-rg-dev-single', log.append)
    diagnostics.observe()
    diagnostics.observe()
    assert ecs.calls[0] == ('list_tasks', {'cluster': 'mhdg-rg-dev-single', 'serviceName': 'mh', 'desiredStatus': 'STOPPED'})
    assert len(diagnostics.records) == 1
    record = diagnostics.records[0]
    assert record['task'] == 'abc123' and record['stopCode'] == 'EssentialContainerExited'
    assert record['stoppedReason'] == 'Essential container in task exited'
    assert record['containers'] == [{'name': 'fetch-jar', 'exitCode': 0, 'reason': None},
                                    {'name': 'mh', 'exitCode': 1, 'reason': None}]
    assert record['logTail']['mh/mh/abc123'] == ['Starting MetaheuristicApplication', 'APPLICATION FAILED TO START']
    assert set(record['logTail']) == {'mh/mh/abc123', 'fetch-jar/fetch-jar/abc123'}
    assert any('abc123' in line and 'Essential container' in line for line in log)
    assert any('APPLICATION FAILED TO START' in line for line in log)


def test_diagnostics_that_are_refused_are_noted_once_and_do_not_fail_the_step():
    denied = ClientError({'Error': {'Code': 'AccessDeniedException', 'Message': 'not authorized'}}, 'ListTasks')
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single', resources=STACK_RESOURCES)
    log = []
    diagnostics = EcsDiagnostics(DiagSession(FakeEcs(error=denied)), cf, 'mhdg-rg-dev-single', log.append)
    diagnostics.observe()
    diagnostics.observe()
    assert diagnostics.records == []
    assert len([line for line in log if 'AccessDeniedException' in line]) == 1


def test_a_cluster_already_deleted_by_the_rollback_is_not_an_error():
    gone = ClientError({'Error': {'Code': 'ClusterNotFoundException', 'Message': 'Cluster not found.'}}, 'ListTasks')
    cf = FakeCloudFormation(stack_name='mhdg-rg-dev-single', resources=STACK_RESOURCES)
    log = []
    diagnostics = EcsDiagnostics(DiagSession(FakeEcs(error=gone)), cf, 'mhdg-rg-dev-single', log.append)
    diagnostics.observe()
    assert diagnostics.records == [] and log == []


def test_a_failed_create_reports_the_stopped_tasks_seen_while_it_was_in_progress():
    cf = SteppingCloudFormation(['CREATE_IN_PROGRESS', 'ROLLBACK_COMPLETE'], stack_name='mhdg-rg-dev-single',
                                resources=STACK_RESOURCES, events=[FAILED_SERVICE])
    session = FakeSession(cf)
    session.client = DiagSessionWithCf(cf, FakeEcs([STOPPED_TASK])).client
    log = []
    report, code = step_deploy_stack(session, ctx(stack='single', template=TEMPLATE, log=log.append), production=True,
                                     sleep=lambda s: None)
    assert code == 1 and report['statusAfter'] == 'ROLLBACK_COMPLETE'
    assert [t['task'] for t in report['stoppedTasks']] == ['abc123']


class DiagSessionWithCf(DiagSession):
    def __init__(self, cf, ecs):
        super().__init__(ecs)
        self.clients['cloudformation'] = cf