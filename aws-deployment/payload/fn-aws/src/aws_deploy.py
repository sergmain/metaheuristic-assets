# mh.asset.aws-deploy-step - one step of deploying an MHDG-RG stack, chosen by meta 'step':
#
#   upload-artifact  a file on the Processor's box (input artifact-path) -> s3://<template bucket>/<prefix><name>,
#                    skipped when the object there already has the same sha256
#   deploy-stack     the template (input template: the template text, or one line naming a template file on the
#                    Processor's box - that file is read and its path goes into the report) as stack
#                    mhdg-rg-<deployment>-<meta stack>, through a change
#                    set with RoleARN = the CloudFormation service role; parameters: Deployment, the artifact's
#                    bucket and key (meta parameters-from-artifact = "<BucketParam>,<KeyParam>"), and the JSON object
#                    of input parameters if bound
#   http-check       GET the stack output named by meta url-output until it answers 200 or the wait runs out
#   iam-check        the deployed Dispatcher (MH with AWS-only 3A) accepts a request signed with this step's IAM role -
#                    the deploy role, which the stack must map (13-mh-single-aws-3a.yaml: AdminRoleArn) - and refuses one
#                    without a credential: GET <Dispatcher><meta iam-check-path> -> 200 signed, 401 unsigned
#
# State first, like aws_shutdown: a step reads before it acts and skips what is done. A stack left in
# ROLLBACK_COMPLETE by a failed first create is deleted and created again - it accepts nothing else. Mode is the
# production input (DAHF): exactly true -> the account is changed; anything else -> synthetic.

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from aws_credential import assume_role_session, credential_session
from cfn_stack import (change_lines, change_set_type, create_change_set, execute_change_set, failed_events,
                       no_changes, stack_outputs, stack_summary, status_by_id, template_plan, wait_for)
from mh_task import is_production, meta_value, output_target, read_input, require_meta, write_text

FUNCTION_TYPE = 'mh.asset.aws-deploy-step'
SESSION_SECONDS = 3600
CHANGE_SET_WAIT = {'Delay': 5, 'MaxAttempts': 120}
STACK_WAIT = {'Delay': 15, 'MaxAttempts': 200}      # 50 min, under the .mhsc timeout of 3600 s
CAPABILITIES = ['CAPABILITY_NAMED_IAM']
HTTP_ATTEMPT_SECONDS = 15
HTTP_TIMEOUT_SECONDS = 10
TEMPLATE_FILE_SUFFIXES = ('.yaml', '.yml', '.json', '.template')
FAILED_EVENTS_LIMIT = 50
STOPPED_TASKS_LIMIT = 5
LOG_TAIL_LINES = 30
LOG_STREAMS_SCANNED = 50
# MH's IAM machine authentication (mh-aws, IamSignedRequest): 'Authorization: MH-AWS-IAM <base64 of the JSON
# {method, url, headers, body}>' of an STS GetCallerIdentity request signed with X-MH-Server-ID among its signed headers
IAM_SCHEME = 'MH-AWS-IAM'
SERVER_ID_HEADER = 'X-MH-Server-ID'
STS_GET_CALLER_IDENTITY = 'Action=GetCallerIdentity&Version=2011-06-15'
STS_CONTENT_TYPE = 'application/x-www-form-urlencoded; charset=utf-8'
IAM_ANSWER_CHARS = 2000


def stack_name(deployment, suffix):
    return 'mhdg-rg-' + deployment + '-' + suffix


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------------------------------
# THE STEPS - each (session, ctx, production) -> (report fields, exit code)

def step_upload_artifact(session, ctx, production):
    path = ctx['artifactPath']
    if not os.path.isfile(path):
        raise ValueError('the artifact ' + path + ' does not exist on this box')
    bucket = ctx['templateBucket']
    key = (ctx.get('artifactPrefix') or '') + os.path.basename(path)
    sha = sha256_of(path)
    size = os.path.getsize(path)
    report = {'bucket': bucket, 'key': key, 'size': size, 'sha256': sha}
    s3 = session.client('s3')
    existing = None
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=key):
        existing = next((o for o in page.get('Contents', []) if o['Key'] == key), existing)
    if existing is not None and s3.head_object(Bucket=bucket, Key=key).get('Metadata', {}).get('sha256') == sha:
        report['result'] = 'skip - s3://' + bucket + '/' + key + ' already holds this artifact'
        return report, 0
    if not production:
        report['result'] = 'synthetic - would upload ' + str(size) + ' bytes to s3://' + bucket + '/' + key
        return report, 0
    s3.upload_file(path, bucket, key, ExtraArgs={'Metadata': {'sha256': sha}})
    report['result'] = 'uploaded to s3://' + bucket + '/' + key
    return report, 0


def own_public_ip():
    """This box's public IPv4 as AWS sees it."""
    with urllib.request.urlopen('https://checkip.amazonaws.com', timeout=HTTP_TIMEOUT_SECONDS) as answer:
        return answer.read().decode('ascii').strip()


def deploy_parameters(ctx, own_ip=own_public_ip):
    params = {'Deployment': ctx['deployment']}
    params.update(ctx.get('parameters') or {})
    if ctx.get('autoCidrParameter'):
        params[ctx['autoCidrParameter']] = own_ip() + '/32'
    names = ctx.get('parametersFromArtifact')
    if names:
        bucket_param, key_param = [n.strip() for n in names.split(',')]
        artifact = ctx.get('artifact') or {}
        if not artifact.get('bucket') or not artifact.get('key'):
            raise ValueError('meta parameters-from-artifact needs the upload-artifact report as input artifact')
        params[bucket_param], params[key_param] = artifact['bucket'], artifact['key']
    return params


def template_source(value):
    """(template text, template file path or None). The template input holds the template itself or - one line naming an
    existing file - the path of the template on the Processor's box, which is then read. One line that names no file
    but ends like a template file name is refused here rather than sent to CloudFormation as a template."""
    candidate = (value or '').strip()
    if candidate and '\n' not in candidate:
        if os.path.isfile(candidate):
            with open(candidate, 'r', encoding='utf-8') as f:
                return f.read(), candidate
        if candidate.lower().endswith(TEMPLATE_FILE_SUFFIXES):
            raise ValueError('the template file ' + candidate + ' does not exist on this box')
    return value or '', None


class EcsDiagnostics:
    """Why the tasks of the stack's ECS services stopped, read while the stack is still in progress: a failed create
    rolls back and deletes the cluster and the log group, and with them the only record of it. Each stopped task is
    recorded once - its stop code and reason, each container's exit code and reason, the tail of its log streams -
    and written to the console. Read-only. A read that is refused is noted once and the deployment goes on without
    it; a cluster or a log group the rollback has already deleted is not an error."""

    def __init__(self, session, cf, stack_name, log):
        self.session = session
        self.cf = cf
        self.stack_name = stack_name
        self.log = log
        self.records = []
        self.seen = set()
        self.refused = False

    def observe(self):
        from botocore.exceptions import BotoCoreError, ClientError
        if self.refused or len(self.records) >= STOPPED_TASKS_LIMIT:
            return
        try:
            services, groups = self.targets()
            for service_arn in services:
                self.observe_service(service_arn, groups)
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code', '')
            if 'AccessDenied' in code or code in ('UnauthorizedOperation', 'UnauthorizedException'):
                self.refused = True
                self.log('stopped tasks not readable: ' + code + ' - ' + str(e))
        except BotoCoreError:
            pass  # a transient failure of one round; the next round reads again

    def targets(self):
        """(ECS service ARNs, log group names) of the stack's resources that exist by now."""
        services, groups = [], []
        for r in self.cf.describe_stack_resources(StackName=self.stack_name).get('StackResources', []):
            physical = r.get('PhysicalResourceId')
            if not physical:
                continue
            if r.get('ResourceType') == 'AWS::ECS::Service' and ':service/' in physical:
                services.append(physical)
            elif r.get('ResourceType') == 'AWS::Logs::LogGroup':
                groups.append(physical)
        return services, groups

    def observe_service(self, service_arn, groups):
        from botocore.exceptions import ClientError
        cluster, service = service_arn.split(':service/', 1)[1].split('/', 1)
        ecs = self.session.client('ecs')
        try:
            arns = ecs.list_tasks(cluster=cluster, serviceName=service, desiredStatus='STOPPED').get('taskArns', [])
            arns = [a for a in arns if a not in self.seen][:STOPPED_TASKS_LIMIT]
            tasks = ecs.describe_tasks(cluster=cluster, tasks=arns).get('tasks', []) if arns else []
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') in ('ClusterNotFoundException', 'ServiceNotFoundException'):
                return  # deleted by the rollback
            raise
        for task in tasks:
            # a task still stopping has no final exit codes yet - it is read again at the next round
            if task.get('lastStatus') == 'STOPPED' and len(self.records) < STOPPED_TASKS_LIMIT:
                self.seen.add(task['taskArn'])
                self.record(task, groups)

    def record(self, task, groups):
        task_id = task['taskArn'].rsplit('/', 1)[-1]
        containers = [{'name': c.get('name'), 'exitCode': c.get('exitCode'), 'reason': c.get('reason')}
                      for c in task.get('containers', [])]
        entry = {'task': task_id, 'stopCode': task.get('stopCode'), 'stoppedReason': task.get('stoppedReason'),
                 'containers': containers, 'logTail': self.log_tail(task_id, groups)}
        self.records.append(entry)
        self.log('task ' + task_id + ' stopped: ' + str(entry['stopCode']) + ' - ' + str(entry['stoppedReason']))
        for c in containers:
            self.log('  container ' + str(c['name']) + ': exit code ' + str(c['exitCode'])
                     + (' - ' + c['reason'] if c['reason'] else ''))
        for stream, lines in entry['logTail'].items():
            self.log('  log ' + stream + ':')
            for line in lines:
                self.log('    ' + line)

    def log_tail(self, task_id, groups):
        """{stream name: its last lines} of the streams of this task - an awslogs stream ends with the task id."""
        from botocore.exceptions import BotoCoreError, ClientError
        tails = {}
        logs = self.session.client('logs')
        for group in groups:
            try:
                streams = logs.describe_log_streams(logGroupName=group, orderBy='LastEventTime', descending=True,
                                                    limit=LOG_STREAMS_SCANNED).get('logStreams', [])
                for stream in streams:
                    name = stream['logStreamName']
                    if name.endswith('/' + task_id):
                        events = logs.get_log_events(logGroupName=group, logStreamName=name, limit=LOG_TAIL_LINES,
                                                     startFromHead=False).get('events', [])
                        tails[name] = [e.get('message', '').rstrip() for e in events]
            except (ClientError, BotoCoreError) as e:
                tails[group + ' (not readable)'] = [str(e)]
        return tails


def log_failures(log, title, failures):
    """The failed stack events go to the console as well as into the report: a re-run of the Task resets its outputs,
    and with them the report, while the Dispatcher keeps the console of every attempt."""
    for f in failures:
        log(title + ': ' + str(f.get('logicalId')) + ' ' + str(f.get('status')) + ' - ' + str(f.get('reason')))


def step_deploy_stack(session, ctx, production, sleep=time.sleep):
    cf = session.client('cloudformation')
    name = stack_name(ctx['deployment'], ctx['stack'])
    params = deploy_parameters(ctx)
    status, stack_id = stack_summary(cf, name)
    report = {'stack': name, 'statusBefore': status, 'parameters': params}
    if ctx.get('templateFile'):
        report['templateFile'] = ctx['templateFile']
    report['template'] = template_plan(cf, ctx['template'])
    log = ctx['log']
    if status == 'ROLLBACK_COMPLETE':
        # why the earlier create failed - read before the stack is deleted and created again
        report['previousFailures'] = failed_events(cf, stack_id or name, FAILED_EVENTS_LIMIT)
        log_failures(log, 'earlier create failed', report['previousFailures'])
        if not production:
            report['result'] = 'synthetic - would delete the failed stack and create it again'
            return report, 0
        log('stack ' + name + ' is ROLLBACK_COMPLETE - deleting it before creating it again')
        cf.delete_stack(StackName=name, RoleARN=ctx['cfnRoleArn'])
        if not wait_for(cf, 'stack_delete_complete', stack_id, STACK_WAIT):
            report.update(failures=failed_events(cf, stack_id), result='the failed stack could not be deleted')
            return report, 1
        status = None
    kind = change_set_type(name, status)
    report['changeSetType'] = kind
    if not production:
        report['result'] = 'synthetic - would ' + kind.lower() + ' ' + name
        return report, 0
    change_set_name = name + '-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime())
    extra = {'Parameters': [{'ParameterKey': k, 'ParameterValue': str(v)} for k, v in params.items()],
             'RoleARN': ctx['cfnRoleArn']}
    tags = [{'Key': 'Application', 'Value': 'MHDG-RG'}, {'Key': 'Deployment', 'Value': ctx['deployment']}]
    change_set = create_change_set(cf, name, change_set_name, kind, ctx['template'], CAPABILITIES, tags,
                                   CHANGE_SET_WAIT, extra)
    if no_changes(change_set):
        cf.delete_change_set(StackName=name, ChangeSetName=change_set_name)
        report.update(outputs=stack_outputs(cf, name), result='skip - nothing to change')
        return report, 0
    if change_set.get('Status') != 'CREATE_COMPLETE':
        report['result'] = 'change set ' + str(change_set.get('Status')) + ': ' + str(change_set.get('StatusReason'))
        return report, 1
    report['changes'] = change_lines(change_set)
    diagnostics = EcsDiagnostics(session, cf, name, log)
    ok, after, failures = execute_change_set(cf, name, change_set_name, kind, STACK_WAIT, observe=diagnostics.observe,
                                             sleep=sleep)
    report['statusAfter'] = after
    if diagnostics.records:
        report['stoppedTasks'] = diagnostics.records
    if not ok:
        log_failures(log, 'failed', failures)
        report.update(failures=failures, result='stack ' + name + ' is ' + str(after) + ' - not completed')
        return report, 1
    report.update(outputs=stack_outputs(cf, name), result='stack ' + name + ' is ' + str(after))
    return report, 0


def http_get(url):
    """(status code or None, detail)."""
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_SECONDS) as answer:
            return answer.status, answer.read(200).decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, str(e.reason)
    except (urllib.error.URLError, OSError) as e:
        return None, str(e)


def task_public_ips(session, security_group_id):
    """Public IPs of the in-use network interfaces carrying the group - a Fargate task's ENI, found without ECS
    permissions."""
    answer = session.client('ec2').describe_network_interfaces(
        Filters=[{'Name': 'group-id', 'Values': [security_group_id]}, {'Name': 'status', 'Values': ['in-use']}])
    return [ni['Association']['PublicIp'] for ni in answer.get('NetworkInterfaces', [])
            if ni.get('Association', {}).get('PublicIp')]


def deployed_outputs(session, ctx):
    """The stack's outputs - from the deploy report when it carries them, else read from the stack; {} when there is no
    stack."""
    outputs = (ctx.get('deployReport') or {}).get('outputs') or {}
    if not outputs:
        cf = session.client('cloudformation')
        name = stack_name(ctx['deployment'], ctx['stack'])
        status, _ = stack_summary(cf, name)
        outputs = stack_outputs(cf, name) if status else {}
    return outputs


def step_http_check(session, ctx, production, get=http_get, sleep=time.sleep, ips=task_public_ips):
    outputs = deployed_outputs(session, ctx)
    url = outputs.get(ctx['urlOutput'])
    if not url:
        result = 'skip - no stack output ' + ctx['urlOutput'] + ' (nothing deployed)'
        return {'result': result}, 0 if not production else 1
    group = outputs.get(ctx['ipFromOutput']) if ctx.get('ipFromOutput') else None
    attempts = []
    deadline = ctx.get('waitSeconds', 900)
    started = time.monotonic()
    while True:
        if group:
            found = ips(session, group)
            target = url.replace('{ip}', found[0]) if found else None
        else:
            target = url
        code, detail = get(target) if target else (None, 'no task with a public IP yet')
        if target:
            url_seen = target
        attempts.append({'second': int(time.monotonic() - started), 'status': code, 'detail': detail[:120]})
        if code == 200:
            return {'url': url_seen, 'attempts': attempts[-5:], 'tries': len(attempts),
                    'result': '200 from ' + url_seen + ' after ' + str(len(attempts)) + ' attempt(s)'}, 0
        if not production or time.monotonic() - started > deadline:
            break
        sleep(HTTP_ATTEMPT_SECONDS)
    last = attempts[-1]
    report = {'url': url, 'attempts': attempts[-5:], 'tries': len(attempts),
              'result': ('synthetic - ' if not production else 'NO 200 - ') + 'last answer ' + str(last['status'])
                        + ' (' + last['detail'] + ')'}
    return report, 0 if not production else 1


def sts_endpoint(region):
    """The regional STS endpoint, in the form MH compares (mh.3a.iam.sts-endpoint's default)."""
    return 'https://sts.' + region + '.amazonaws.com/'


def signed_caller_identity(credentials, region, server_id):
    """The value after 'MH-AWS-IAM ' of MH's Authorization header: base64 of the JSON {method, url, headers, body} of an
    STS GetCallerIdentity request signed (SigV4, service sts) with these credentials, X-MH-Server-ID = server_id among
    the signed headers - what MH's Processor builds (IamDispatcherCredentialProvider). The Dispatcher sends it on to its
    regional STS endpoint and learns from STS's answer who signed it; no secret travels. Host is signed, not sent: the
    Dispatcher's HTTP client sets it from the URL."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    url = sts_endpoint(region)
    request = AWSRequest(method='POST', url=url, data=STS_GET_CALLER_IDENTITY,
                         headers={'Content-Type': STS_CONTENT_TYPE, SERVER_ID_HEADER: server_id})
    SigV4Auth(credentials, 'sts', region).add_auth(request)
    signed = {'method': 'POST', 'url': url, 'headers': {name: [value] for name, value in request.headers.items()},
              'body': STS_GET_CALLER_IDENTITY}
    return base64.b64encode(json.dumps(signed).encode('utf-8')).decode('ascii')


def dispatcher_url(check_url, path):
    """The check URL's scheme and host:port with another path."""
    parts = urllib.parse.urlsplit(check_url)
    return parts.scheme + '://' + parts.netloc + path


def mh_get(url, authorization):
    """(status code or None, the answer: its body for 2xx, WWW-Authenticate or the reason otherwise)."""
    headers = {'Accept': 'application/json'}
    if authorization:
        headers['Authorization'] = authorization
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=HTTP_TIMEOUT_SECONDS) as answer:
            return answer.status, answer.read(IAM_ANSWER_CHARS).decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get('WWW-Authenticate') or str(e.reason)
    except (urllib.error.URLError, OSError) as e:
        return None, str(e)


def step_iam_check(session, ctx, production, get=mh_get, ips=task_public_ips):
    """GET <Dispatcher><iam-check-path> twice: without a credential (expected 401) and signed with the IAM role of this
    step's session (expected 200) - the role must be mapped in MH with a role the path allows. The server ID signed is
    the stack output named by meta server-id-output (IamServerId). Synthetic: the request is signed, nothing is sent -
    an accepted request makes MH record the role's external account."""
    outputs = deployed_outputs(session, ctx)
    template, server_id = outputs.get(ctx['urlOutput']), outputs.get(ctx['serverIdOutput'])
    missing = [n for n, v in ((ctx['urlOutput'], template), (ctx['serverIdOutput'], server_id)) if not v]
    if missing:
        return {'result': 'skip - no stack output ' + ', '.join(missing) + ' (nothing deployed)'}, 0 if not production else 1
    group = outputs.get(ctx['ipFromOutput']) if ctx.get('ipFromOutput') else None
    found = ips(session, group) if group else []
    if group and not found:
        return {'result': 'no task with a public IP'}, 0 if not production else 1
    url = dispatcher_url(template.replace('{ip}', found[0]) if found else template, ctx['iamPath'])
    region = session.region_name
    header = IAM_SCHEME + ' ' + signed_caller_identity(session.get_credentials().get_frozen_credentials(), region,
                                                       server_id)
    report = {'url': url, 'serverId': server_id, 'stsEndpoint': sts_endpoint(region)}
    if not production:
        report['result'] = 'synthetic - signed GetCallerIdentity for ' + server_id + ', would GET ' + url
        return report, 0
    unsigned_status, unsigned_answer = get(url, None)
    signed_status, signed_answer = get(url, header)
    report.update(unsigned={'status': unsigned_status, 'answer': str(unsigned_answer)[:200]},
                  signed={'status': signed_status, 'answer': str(signed_answer)[:IAM_ANSWER_CHARS]})
    ok = signed_status == 200 and unsigned_status == 401
    report['result'] = ('signed 200, unsigned 401 - ' if ok else 'NOT AS EXPECTED - signed ' + str(signed_status)
                        + ', unsigned ' + str(unsigned_status) + ' - ') + url
    return report, 0 if ok else 1


STEPS = {'upload-artifact': step_upload_artifact, 'deploy-stack': step_deploy_stack, 'http-check': step_http_check,
         'iam-check': step_iam_check}


def execute_step(step, session, ctx, production):
    if step not in STEPS:
        raise ValueError("meta 'step' must be one of " + str(sorted(STEPS)) + ', not ' + repr(step))
    identity = session.client('sts').get_caller_identity()
    mode = 'production' if production else 'synthetic'
    ctx['log']('step ' + step + ', deployment ' + ctx['deployment'] + ', region ' + str(session.region_name)
               + ', mode ' + mode + ', as ' + identity['Arn'])
    fields, code = STEPS[step](session, ctx, production)
    ctx['log']('result: ' + str(fields.get('result')))
    report = {'step': step, 'mode': mode, 'deployment': ctx['deployment'], 'region': session.region_name,
              'caller': identity['Arn']}
    report.update(fields)
    return report, code


# ---------------------------------------------------------------------------------------------------
# THE BOUNDARY

def run(task, credential):
    from aws_shutdown import check_deployment

    metas = task.get('metas') or []
    step = require_meta(metas, 'step')

    def required(role):
        value = (read_input(task, role) or '').strip()
        if not value:
            raise ValueError('the ' + role + ' input is empty')
        return value

    def optional_json(role):
        if meta_value(metas, 'variable-for-' + role) is None:
            return None
        text = read_input(task, role)
        return json.loads(text) if text and text.strip() else None

    ctx = {'deployment': check_deployment(required('deployment')), 'cfnRoleArn': required('cfn-role-arn'),
           'stack': meta_value(metas, 'stack'), 'log': print}
    if step == 'upload-artifact':
        ctx.update(artifactPath=required('artifact-path'), templateBucket=required('template-bucket'),
                   artifactPrefix=meta_value(metas, 'artifact-prefix') or '')
    elif step == 'deploy-stack':
        template, template_file = template_source(read_input(task, 'template'))
        ctx.update(template=template, templateFile=template_file, parameters=optional_json('parameters'),
                   artifact=optional_json('artifact'),
                   parametersFromArtifact=meta_value(metas, 'parameters-from-artifact'),
                   autoCidrParameter=meta_value(metas, 'auto-cidr-parameter'))
        if not ctx['stack'] or not ctx['template'].strip():
            raise ValueError("deploy-stack needs meta 'stack' and a non-empty template input")
    elif step == 'http-check':
        ctx.update(deployReport=optional_json('deploy-report'), urlOutput=require_meta(metas, 'url-output'),
                   ipFromOutput=meta_value(metas, 'ip-from-output'),
                   waitSeconds=int(meta_value(metas, 'wait-seconds') or 900))
    elif step == 'iam-check':
        ctx.update(deployReport=optional_json('deploy-report'), urlOutput=require_meta(metas, 'url-output'),
                   ipFromOutput=meta_value(metas, 'ip-from-output'),
                   serverIdOutput=meta_value(metas, 'server-id-output') or 'IamServerId',
                   iamPath=require_meta(metas, 'iam-check-path'))
    region = required('region')
    deploy_role = required('deploy-role-arn')
    production = is_production(read_input(task, 'production'))
    report_target = output_target(task, 'report')
    if credential is None:
        raise ValueError('no credential was handed over: the Function descriptor must declare the Vault entry as '
                         'api.keyCode, but the params file carries no secretPort / checkCode')
    session = assume_role_session(credential_session(credential, region), deploy_role, 'mh-deploy-' + step,
                                  SESSION_SECONDS)
    report, code = execute_step(step, session, ctx, production)
    write_text(report_target, json.dumps(report, indent=2, ensure_ascii=False))
    return code


def main(argv):
    from botocore.exceptions import BotoCoreError, ClientError
    import yaml
    from mh_secret_client import exchange, extract_secret_fields, zero

    print(FUNCTION_TYPE)
    print('Cwd: ', os.getcwd())
    print('Script: ', os.path.abspath(__file__))
    # the LAST positional argument is always the absolute path to the params file
    with open(argv[len(argv) - 1], 'r', encoding='utf-8') as stream:
        params = yaml.load(stream, Loader=yaml.FullLoader)
    # FIRST, before anything that can take time: the Processor's accept() waits 10 seconds for this connection
    port, check_code = extract_secret_fields(params)
    try:
        credential = exchange(port, check_code) if port is not None else None
    except OSError as e:
        print('FAILED: the secret handoff did not complete: ' + str(e))
        return 1
    try:
        return run(params['task'], credential)
    except (ValueError, RuntimeError, OSError, ClientError, BotoCoreError) as e:
        print('FAILED: ' + type(e).__name__ + ': ' + str(e))
        return 1
    finally:
        if credential is not None:
            zero(credential)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
