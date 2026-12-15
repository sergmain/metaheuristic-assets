import pytest

from aws_deploy import deploy_parameters, step_deploy_stack, step_http_check, step_upload_artifact, template_source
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