# mh.asset.aws-shutdown-step - one step of shutting down an MHDG-RG deployment on AWS (stacks
# mhdg-rg-<deployment>-{ui,service,database,network}); the evidence stack mhdg-rg-<deployment>-storage is never
# deleted here. The .mhsc runs the steps in this order, one Task each:
#
#   plan -> empty-ui-bucket -> delete-stack ui -> delete-stack service -> db-protection-off -> delete-stack database
#        -> delete-stack network -> verify
#
# Every step reads the account first and acts only on what is not done yet, so a repeated run continues from where the
# account is; a step that skips says why, and a real failure is never skipped over. Mode is the production input
# (DAHF): exactly true -> the account is changed; anything else -> synthetic: every step reads and reports what it
# would do.
#
# Credentials: the Vault entry (AWS_DEPLOY_AUTH) is the access key of the IAM user mh-deployer, whose only right is to
# assume the deploy role. Each Task assumes that role for SESSION_SECONDS and passes the CloudFormation service role
# as RoleARN on every stack write - the deploy role allows stack writes only with it.
#
# Two entry points over one core:
#   as an MH Function   python aws_shutdown.py <params file>
#   by hand             python aws_shutdown.py --profile P --region R --deployment D --deploy-role-arn A
#                           --cfn-role-arn B --step S [--stack X] [--plan FILE] [--execute]

import json
import re
import sys

from botocore.exceptions import ClientError

from aws_credential import assume_role_session, credential_session
from cfn_stack import (UPDATABLE, failed_events, stack_outputs, stack_parameters, stack_summary, status_by_id,
                       wait_for)
from mh_task import is_production, meta_value, output_target, read_input, require_meta, write_text

FUNCTION_TYPE = 'mh.asset.aws-shutdown-step'
STORAGE = 'storage'
# single: the stand-alone stack of 10-mh-single.yaml, independent of the others; smoke: its predecessor's name,
# kept so aws-shutdown-1.1 still runs.
DELETION_ORDER = ('smoke', 'single', 'ui', 'service', 'database', 'network')
SESSION_SECONDS = 3600
# 55 minutes: under the .mhsc timeout of 3600 s, so a slow deletion ends with this Function's own report.
STACK_WAIT = {'Delay': 30, 'MaxAttempts': 110}
DELETE_BATCH = 1000
UPDATE_CAPABILITIES = ['CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM']
DEPLOYMENT_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,30}')
# CloudFront is global and tagged in us-east-1; the deployment's own resources are in its region.
GLOBAL_TAG_REGION = 'us-east-1'
ABSENT_CODES = {'404', 'NoSuchBucket', 'NotFoundException', 'ResourceNotFoundException', 'DBClusterNotFoundFault'}


def stack_name(deployment, suffix):
    return 'mhdg-rg-' + deployment + '-' + suffix


def is_live(status):
    """A stack that exists with resources. REVIEW_IN_PROGRESS is a stack record a never-executed change set left."""
    return status is not None and status != 'REVIEW_IN_PROGRESS'


# ---------------------------------------------------------------------------------------------------
# READS SHARED BY THE STEPS

def ui_bucket(cf, deployment):
    name = stack_name(deployment, 'ui')
    status, _ = stack_summary(cf, name)
    return stack_outputs(cf, name).get('UiBucketName') if is_live(status) else None


def bucket_versions(s3, bucket):
    """Every object version and delete marker - what a versioned bucket must lose before it can be deleted."""
    keys = []
    for page in s3.get_paginator('list_object_versions').paginate(Bucket=bucket):
        for item in page.get('Versions', []) + page.get('DeleteMarkers', []):
            keys.append({'Key': item['Key'], 'VersionId': item['VersionId']})
    return keys


def kept_with_ids(cf, name):
    from cfn_template import kept_resources  # PyYAML: imported only when a live stack's template is read

    kept = kept_resources(cf.get_template(StackName=name)['TemplateBody'])
    if not kept:
        return []
    physical = {r['LogicalResourceId']: r.get('PhysicalResourceId')
                for r in cf.describe_stack_resources(StackName=name).get('StackResources', [])}
    return [{'logicalId': lid, 'type': rtype, 'policy': policy, 'physicalId': physical.get(lid)}
            for lid, (rtype, policy) in sorted(kept.items())]


def stack_action(suffix, status):
    if suffix == STORAGE:
        return 'keep - the evidence stack is never deleted by this flow'
    if status is None:
        return 'skip - absent'
    if status == 'DELETE_IN_PROGRESS':
        return 'wait - its deletion is in progress'
    if status == 'DELETE_FAILED':
        return 'delete again - an earlier deletion failed'
    if status.endswith('_IN_PROGRESS') and status != 'REVIEW_IN_PROGRESS':
        return 'stop - the stack is ' + status
    return 'delete'


# ---------------------------------------------------------------------------------------------------
# THE STEPS - each (session, ctx, production) -> (report fields, exit code)

def step_plan(session, ctx, production):
    cf = session.client('cloudformation')
    log, deployment = ctx['log'], ctx['deployment']
    stacks = []
    for suffix in (STORAGE,) + DELETION_ORDER:
        name = stack_name(deployment, suffix)
        status, stack_id = stack_summary(cf, name)
        entry = {'suffix': suffix, 'name': name, 'status': status, 'stackId': stack_id,
                 'action': stack_action(suffix, status), 'kept': kept_with_ids(cf, name) if is_live(status) else []}
        stacks.append(entry)
        log('  ' + name + ': ' + str(status) + ' -> ' + entry['action']
            + ''.join('\n      leaves ' + k['logicalId'] + ' (' + k['type'] + ', ' + k['policy'] + ')' for k in entry['kept']))
    bucket = ui_bucket(cf, deployment)
    ui = {'bucket': bucket, 'objectVersions': len(bucket_versions(session.client('s3'), bucket))} if bucket else None
    database = stack_name(deployment, 'database')
    protection = stack_parameters(cf, database).get('DeletionProtection') if is_live(stack_summary(cf, database)[0]) else None
    present = [s['name'] for s in stacks if s['suffix'] != STORAGE and s['status'] is not None]
    result = ('nothing to shut down - no stack of the deployment exists' if not present
              else 'to delete: ' + ', '.join(present))
    return {'stacks': stacks, 'uiBucket': ui, 'deletionProtection': protection, 'result': result}, 0


def step_empty_ui_bucket(session, ctx, production):
    cf, s3 = session.client('cloudformation'), session.client('s3')
    bucket = ui_bucket(cf, ctx['deployment'])
    if bucket is None:
        return {'result': 'skip - the ui stack is absent'}, 0
    keys = bucket_versions(s3, bucket)
    if not keys:
        return {'bucket': bucket, 'result': 'skip - the bucket is already empty'}, 0
    if not production:
        return {'bucket': bucket, 'objectVersions': len(keys),
                'result': 'synthetic - would delete ' + str(len(keys)) + ' object version(s)'}, 0
    errors = []
    for i in range(0, len(keys), DELETE_BATCH):
        answer = s3.delete_objects(Bucket=bucket, Delete={'Objects': keys[i:i + DELETE_BATCH], 'Quiet': True})
        errors.extend(answer.get('Errors', []))
    left = len(bucket_versions(s3, bucket))
    ok = not errors and left == 0
    return {'bucket': bucket, 'deleted': len(keys) - len(errors), 'errors': errors[:20], 'left': left,
            'result': 'emptied' if ok else 'NOT emptied - ' + str(len(errors)) + ' error(s), ' + str(left) + ' left'}, \
        0 if ok else 1


def step_db_protection_off(session, ctx, production):
    cf = session.client('cloudformation')
    name = stack_name(ctx['deployment'], 'database')
    status, stack_id = stack_summary(cf, name)
    if not is_live(status):
        return {'stack': name, 'result': 'skip - the database stack is absent'}, 0
    params = stack_parameters(cf, name)
    current = params.get('DeletionProtection')
    if current is None:
        return {'stack': name, 'result': 'skip - the stack has no DeletionProtection parameter'}, 0
    if current == 'false':
        return {'stack': name, 'result': 'skip - DeletionProtection is already false'}, 0
    if status not in UPDATABLE:
        return {'stack': name, 'status': status, 'result': 'stack is ' + status + ' - it cannot be updated'}, 1
    if not production:
        return {'stack': name, 'result': 'synthetic - would update DeletionProtection ' + current + ' -> false'}, 0
    cf.update_stack(StackName=name, UsePreviousTemplate=True, Capabilities=UPDATE_CAPABILITIES,
                    RoleARN=ctx['cfnRoleArn'],
                    Parameters=[{'ParameterKey': k, 'UsePreviousValue': True} for k in params if k != 'DeletionProtection']
                    + [{'ParameterKey': 'DeletionProtection', 'ParameterValue': 'false'}])
    ok = wait_for(cf, 'stack_update_complete', stack_id, STACK_WAIT)
    after = status_by_id(cf, stack_id)
    report = {'stack': name, 'statusAfter': after}
    if not ok:
        report.update(failures=failed_events(cf, stack_id), result='update did not complete: ' + after)
        return report, 1
    report['result'] = 'DeletionProtection is now false'
    return report, 0


def step_delete_stack(session, ctx, production):
    suffix = ctx.get('stack')
    if suffix not in DELETION_ORDER:
        raise ValueError("meta 'stack' must be one of " + str(DELETION_ORDER) + ', not ' + repr(suffix))
    cf = session.client('cloudformation')
    name = stack_name(ctx['deployment'], suffix)
    status, stack_id = stack_summary(cf, name)
    report = {'stack': name, 'statusBefore': status, 'stackId': stack_id}
    if status is None:
        report['result'] = 'skip - absent'
        return report, 0
    action = stack_action(suffix, status)
    if action.startswith('stop'):
        report['result'] = action
        return report, 1
    if not production:
        report['result'] = 'synthetic - would ' + action
        return report, 0
    if status != 'DELETE_IN_PROGRESS':
        cf.delete_stack(StackName=name, RoleARN=ctx['cfnRoleArn'])
    ok = wait_for(cf, 'stack_delete_complete', stack_id, STACK_WAIT)
    after = status_by_id(cf, stack_id)
    report['statusAfter'] = after
    if not ok or after != 'DELETE_COMPLETE':
        report.update(failures=failed_events(cf, stack_id), result='not deleted: ' + after)
        return report, 1
    report['result'] = 'deleted'
    return report, 0


def skipped_on_delete(cf, stack_id):
    skipped = set()
    for page in cf.get_paginator('describe_stack_events').paginate(StackName=stack_id):
        for event in page.get('StackEvents', []):
            if event.get('ResourceStatus') == 'DELETE_SKIPPED':
                skipped.add(event['LogicalResourceId'])
    return skipped


def leftover_state(session, kept):
    """Whether a resource the deletion was expected to leave is there - by its own service's describe call."""
    rtype, pid = kept['type'], kept.get('physicalId')
    if not pid:
        return 'unknown - no physical id was recorded'
    try:
        if rtype == 'AWS::S3::Bucket':
            session.client('s3').head_bucket(Bucket=pid)
            return 'exists'
        if rtype == 'AWS::KMS::Key':
            return 'exists, ' + session.client('kms').describe_key(KeyId=pid)['KeyMetadata']['KeyState']
        if rtype == 'AWS::Logs::LogGroup':
            groups = session.client('logs').describe_log_groups(logGroupNamePrefix=pid).get('logGroups', [])
            return 'exists' if any(g.get('logGroupName') == pid for g in groups) else 'absent'
        if rtype == 'AWS::RDS::DBCluster':
            snaps = session.client('rds').describe_db_cluster_snapshots(DBClusterIdentifier=pid).get('DBClusterSnapshots', [])
            ids = [s['DBClusterSnapshotIdentifier'] for s in snaps]
            return (str(len(ids)) + ' snapshot(s): ' + ', '.join(ids)) if ids else 'no snapshot'
        return 'not checked (' + str(rtype) + ')'
    except ClientError as e:
        code = str(e.response.get('Error', {}).get('Code'))
        return 'absent' if code in ABSENT_CODES else 'unknown - ' + code


def tagged_resources(session, deployment):
    regions = [session.region_name] + ([GLOBAL_TAG_REGION] if session.region_name != GLOBAL_TAG_REGION else [])
    hits = []
    for region in regions:
        tagging = session.client('resourcegroupstaggingapi', region_name=region)
        for page in tagging.get_paginator('get_resources').paginate(
                TagFilters=[{'Key': 'Deployment', 'Values': [deployment]}]):
            for mapping in page.get('ResourceTagMappingList', []):
                hits.append({'arn': mapping['ResourceARN'],
                             'tags': {t['Key']: t['Value'] for t in mapping.get('Tags', [])}})
    return hits


def classify_tag_hits(hits, storage_stack, expected):
    """kept: resources of the evidence stack; expected: what a deleted stack was meant to leave; unexpected: the rest.
    The tagging index can lag a deletion by minutes, so an unexpected hit right after a run may already be gone."""
    out = {'kept': [], 'expected': [], 'unexpected': []}
    for hit in hits:
        stack = hit['tags'].get('aws:cloudformation:stack-name')
        logical_id = hit['tags'].get('aws:cloudformation:logical-id')
        if stack == storage_stack:
            out['kept'].append(hit['arn'])
        elif (stack, logical_id) in expected:
            out['expected'].append(hit['arn'])
        else:
            out['unexpected'].append({'arn': hit['arn'], 'stack': stack, 'logicalId': logical_id})
    return out


def step_verify(session, ctx, production):
    plan = ctx.get('plan')
    if not plan or 'stacks' not in plan:
        raise ValueError('verify needs the plan step\'s report as its plan input')
    cf = session.client('cloudformation')
    deployment = ctx['deployment']
    stacks, expected, not_gone, odd_skips = [], set(), [], []
    for entry in plan['stacks']:
        status_now, _ = stack_summary(cf, entry['name'])
        item = {'name': entry['name'], 'statusBefore': entry['status'], 'statusNow': status_now}
        if entry['suffix'] != STORAGE:
            kept = entry.get('kept') or []
            expected |= {(entry['name'], k['logicalId']) for k in kept}
            if status_now is not None:
                not_gone.append(entry['name'])
            elif entry.get('stackId'):
                skipped = skipped_on_delete(cf, entry['stackId'])
                item['deleteSkipped'] = sorted(skipped)
                item['unexpectedSkips'] = sorted(skipped - {k['logicalId'] for k in kept})
                odd_skips.extend(entry['name'] + '/' + s for s in item['unexpectedSkips'])
                item['leftovers'] = [dict(k, state=leftover_state(session, k)) for k in kept]
        stacks.append(item)
    tags = classify_tag_hits(tagged_resources(session, deployment), stack_name(deployment, STORAGE), expected)
    clean = not not_gone and not odd_skips and not tags['unexpected']
    if clean:
        result = 'clean - every stack but storage is gone, and only the expected resources are left'
    else:
        result = ('still present: ' + str(not_gone) if not_gone else '') + \
                 (' unexpected DELETE_SKIPPED: ' + str(odd_skips) if odd_skips else '') + \
                 (' unexpected tagged resources: ' + str(len(tags['unexpected'])) if tags['unexpected'] else '')
        result = ('synthetic - ' if not production else 'NOT clean - ') + result.strip()
    return {'stacks': stacks, 'tagged': tags, 'result': result}, 0 if (clean or not production) else 1


STEPS = {
    'plan': step_plan,
    'empty-ui-bucket': step_empty_ui_bucket,
    'db-protection-off': step_db_protection_off,
    'delete-stack': step_delete_stack,
    'verify': step_verify,
}


def execute_step(step, session, ctx, production):
    if step not in STEPS:
        raise ValueError("meta 'step' must be one of " + str(sorted(STEPS)) + ', not ' + repr(step))
    identity = session.client('sts').get_caller_identity()
    mode = 'production' if production else 'synthetic'
    ctx['log']('step ' + step + (' ' + ctx['stack'] if ctx.get('stack') else '') + ', deployment '
               + ctx['deployment'] + ', region ' + str(session.region_name) + ', mode ' + mode + ', as ' + identity['Arn'])
    fields, code = STEPS[step](session, ctx, production)
    ctx['log']('result: ' + str(fields.get('result')))
    report = {'step': step, 'mode': mode, 'deployment': ctx['deployment'], 'region': session.region_name,
              'caller': identity['Arn']}
    report.update(fields)
    return report, code


def check_deployment(deployment):
    if not deployment or not DEPLOYMENT_NAME.fullmatch(deployment):
        raise ValueError('deployment must match ' + DEPLOYMENT_NAME.pattern + ', not ' + repr(deployment))
    return deployment


# ---------------------------------------------------------------------------------------------------
# THE BOUNDARY

def run(task, credential):
    metas = task.get('metas') or []
    step = require_meta(metas, 'step')

    def required(role):
        value = (read_input(task, role) or '').strip()
        if not value:
            raise ValueError('the ' + role + ' input is empty')
        return value

    region = required('region')
    deployment = check_deployment(required('deployment'))
    deploy_role = required('deploy-role-arn')
    cfn_role = required('cfn-role-arn')
    production = is_production(read_input(task, 'production'))
    plan = json.loads(required('plan')) if step == 'verify' else None
    report_target = output_target(task, 'report')
    if credential is None:
        raise ValueError('no credential was handed over: the Function descriptor must declare the Vault entry as '
                         'api.keyCode, but the params file carries no secretPort / checkCode')

    base = credential_session(credential, region)
    session = assume_role_session(base, deploy_role, 'mh-shutdown-' + step, SESSION_SECONDS)
    ctx = {'deployment': deployment, 'cfnRoleArn': cfn_role, 'stack': meta_value(metas, 'stack'), 'plan': plan,
           'log': print}
    report, code = execute_step(step, session, ctx, production)
    write_text(report_target, json.dumps(report, indent=2, ensure_ascii=False))
    return code


def manual(argv):
    import argparse
    import boto3

    parser = argparse.ArgumentParser(prog='aws_shutdown.py')
    for flag in ('--profile', '--region', '--deployment', '--deploy-role-arn', '--cfn-role-arn', '--step'):
        parser.add_argument(flag, required=True)
    parser.add_argument('--stack')
    parser.add_argument('--plan', help='path to the plan step\'s report (verify only)')
    parser.add_argument('--execute', action='store_true', help='production: change the account')
    args = parser.parse_args(argv)
    plan = None
    if args.plan:
        with open(args.plan, 'r', encoding='utf-8') as f:
            plan = json.load(f)
    base = boto3.Session(profile_name=args.profile, region_name=args.region)
    session = assume_role_session(base, args.deploy_role_arn, 'mh-shutdown-' + args.step, SESSION_SECONDS)
    ctx = {'deployment': check_deployment(args.deployment), 'cfnRoleArn': args.cfn_role_arn, 'stack': args.stack,
           'plan': plan, 'log': print}
    report, code = execute_step(args.step, session, ctx, args.execute)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return code


def main(argv):
    from botocore.exceptions import BotoCoreError

    if '--profile' in argv:
        try:
            return manual(argv[1:])
        except (ValueError, RuntimeError, OSError, ClientError, BotoCoreError) as e:
            print('FAILED: ' + type(e).__name__ + ': ' + str(e))
            return 1

    # imported here: the core above must stay importable by a test on a box without PyYAML
    import os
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
