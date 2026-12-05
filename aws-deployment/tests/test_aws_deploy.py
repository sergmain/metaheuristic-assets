import pytest

from aws_deploy import deploy_parameters, step_http_check, step_upload_artifact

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
