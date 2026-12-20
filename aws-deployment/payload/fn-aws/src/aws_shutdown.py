# mh.asset.aws-shutdown-step - one step of shutting down an MHDG-RG deployment on AWS (stacks
# mhdg-rg-<deployment>-{ui,service,database,network}); the evidence stack mhdg-rg-<deployment>-storage is never
# deleted here. The .mhsc runs the steps in this order, one Task each:
#
#   plan -> empty-ui-bucket -> delete-stack ui -> delete-stack service -> db-protection-off -> delete-stack database
#        -> delete-stack network -> verify
#
# Scope zero-spend (process meta scope = "zero-spend", flow aws-shutdown-zero-spend, plan 073): stopping every charge
# instead of stopping the deployment - stack storage is deleted too, and three more steps run after the stacks:
#
#   ... -> delete-stack network -> delete-stack storage -> purge-leftovers -> billing-sweep -> verify
#
# purge-leftovers deletes what the stacks' DeletionPolicy left (buckets, log groups, cluster snapshots) and schedules
# their KMS keys for deletion; an evidence bucket under unexpired COMPLIANCE retention cannot be deleted by anyone and
# is reported as the residual charge. billing-sweep only reads: every billable resource of the account, the
# deployment's (must be none) apart from the rest (reported, never deleted), and Cost Explorer's last days.
#
# Every step reads the account first and acts only on what is not done yet, so a repeated run continues from where the
# account is; a step that skips says why, and a real failure is never skipped over. Mode is the production input
# (DAHF): exactly true -> the account is changed; anything else -> synthetic: every step reads and reports what it
# would do.
#
# Process meta on-failure = "collect" (2026-12-20, aws-shutdown-1.3 / aws-shutdown-zero-spend-1.1): a failure of the
# step - the step's own verdict, or an error raised while it runs (AWS refused, expired credentials, a plan input that
# is a failed plan step's report) - is written into the step's report as failed: true and the Function exits 0, so the
# flow goes on and every later step still stops what it can; the flow's last step (aws-shutdown-summary with
# check = "failed") fails the ExecContext once every step has run. Without the meta a failure exits 1 as before - MH
# keeps no output of a Task in ERROR (the report is lost with it) and SKIPs every step after it. A SourceCode defect
# found before the step starts (a missing meta, input, output or credential) exits 1 either way.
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
from datetime import datetime, timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError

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
ZERO_SPEND = 'zero-spend'
# process meta on-failure: record a failure in the report and exit 0 - see the header
ON_FAILURE_COLLECT = 'collect'
# the minimum AWS allows; a key pending deletion is not charged
KMS_PENDING_DAYS = 7
COST_DAYS = 7


def error_code(e):
    return str(e.response.get('Error', {}).get('Code'))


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


def stack_action(suffix, status, zero_spend=False):
    if suffix == STORAGE and not zero_spend:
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
    cf, s3 = session.client('cloudformation'), session.client('s3')
    log, deployment, zero = ctx['log'], ctx['deployment'], ctx.get('zeroSpend', False)
    stacks = []
    for suffix in (STORAGE,) + DELETION_ORDER:
        name = stack_name(deployment, suffix)
        status, stack_id = stack_summary(cf, name)
        kept = kept_with_ids(cf, name) if is_live(status) else []
        if zero:
            # what purge-leftovers will meet in a bucket the deletion leaves
            kept = [dict(k, **bucket_state(s3, k['physicalId']))
                    if k['type'] == 'AWS::S3::Bucket' and k.get('physicalId') else k for k in kept]
        entry = {'suffix': suffix, 'name': name, 'status': status, 'stackId': stack_id,
                 'action': stack_action(suffix, status, zero), 'kept': kept}
        stacks.append(entry)
        log('  ' + name + ': ' + str(status) + ' -> ' + entry['action']
            + ''.join('\n      leaves ' + k['logicalId'] + ' (' + k['type'] + ', ' + k['policy'] + ')' for k in entry['kept']))
    bucket = ui_bucket(cf, deployment)
    ui = {'bucket': bucket, 'objectVersions': len(bucket_versions(s3, bucket))} if bucket else None
    database = stack_name(deployment, 'database')
    protection = stack_parameters(cf, database).get('DeletionProtection') if is_live(stack_summary(cf, database)[0]) else None
    present = [s['name'] for s in stacks if (zero or s['suffix'] != STORAGE) and s['status'] is not None]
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
    zero = ctx.get('zeroSpend', False)
    allowed = DELETION_ORDER + ((STORAGE,) if zero else ())
    if suffix not in allowed:
        raise ValueError("meta 'stack' must be one of " + str(allowed) + ', not ' + repr(suffix))
    cf = session.client('cloudformation')
    name = stack_name(ctx['deployment'], suffix)
    status, stack_id = stack_summary(cf, name)
    report = {'stack': name, 'statusBefore': status, 'stackId': stack_id}
    if status is None:
        report['result'] = 'skip - absent'
        return report, 0
    action = stack_action(suffix, status, zero)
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


# ---------------------------------------------------------------------------------------------------
# ZERO SPEND: purge-leftovers

def object_versions(s3, bucket):
    """(object versions, delete markers) - only a version can carry an Object Lock retention."""
    versions, markers = [], []
    for page in s3.get_paginator('list_object_versions').paginate(Bucket=bucket):
        versions += [{'Key': v['Key'], 'VersionId': v['VersionId']} for v in page.get('Versions', [])]
        markers += [{'Key': m['Key'], 'VersionId': m['VersionId']} for m in page.get('DeleteMarkers', [])]
    return versions, markers


def lock_mode(s3, bucket):
    """None - no Object Lock; else the default retention mode, or ENABLED when the bucket has none."""
    try:
        cfg = s3.get_object_lock_configuration(Bucket=bucket).get('ObjectLockConfiguration') or {}
    except ClientError as e:
        if error_code(e) == 'ObjectLockConfigurationNotFoundError':
            return None
        raise
    if cfg.get('ObjectLockEnabled') != 'Enabled':
        return None
    return ((cfg.get('Rule') or {}).get('DefaultRetention') or {}).get('Mode') or 'ENABLED'


def bucket_state(s3, bucket):
    try:
        versions, markers = object_versions(s3, bucket)
        return {'objectLock': lock_mode(s3, bucket), 'objectVersions': len(versions), 'deleteMarkers': len(markers)}
    except ClientError as e:
        return {'objectLock': 'unknown - ' + error_code(e)}


def compliance_until(s3, bucket, versions, now):
    """The latest retain-until of a version under unexpired COMPLIANCE retention, or None. No principal, root
    included, deletes such a version before that date - per version, whatever the bucket's default says."""
    latest = None
    for v in versions:
        try:
            retention = s3.get_object_retention(Bucket=bucket, Key=v['Key'], VersionId=v['VersionId']).get('Retention') or {}
        except ClientError as e:
            if error_code(e) in ('NoSuchObjectLockConfiguration', 'ObjectLockConfigurationNotFoundError'):
                continue
            raise
        until = retention.get('RetainUntilDate')
        if retention.get('Mode') == 'COMPLIANCE' and until is not None and until > now:
            latest = until if latest is None or until > latest else latest
    return latest


def purge_bucket(session, k, production, now):
    s3, bucket = session.client('s3'), k['physicalId']
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError as e:
        if error_code(e) in ABSENT_CODES:
            return {'result': 'skip - absent'}
        raise
    mode = lock_mode(s3, bucket)
    versions, markers = object_versions(s3, bucket)
    until = compliance_until(s3, bucket, versions, now) if mode else None
    if until is not None:
        return {'residual': True, 'objectVersions': len(versions),
                'result': 'residual - COMPLIANCE retention until ' + until.isoformat() + ': ' + str(len(versions))
                          + ' object version(s) stay billed until then'}
    if not production:
        return {'result': 'synthetic - would delete ' + str(len(versions)) + ' object version(s), ' + str(len(markers))
                          + ' delete marker(s) and the bucket'}
    keys = versions + markers
    # GOVERNANCE retention gives way only to a request that asks for it; a bucket without Object Lock needs no such ask
    bypass = {'BypassGovernanceRetention': True} if mode else {}
    errors = []
    for i in range(0, len(keys), DELETE_BATCH):
        answer = s3.delete_objects(Bucket=bucket, Delete={'Objects': keys[i:i + DELETE_BATCH], 'Quiet': True}, **bypass)
        errors.extend(answer.get('Errors', []))
    if errors:
        return {'failed': True, 'errors': errors[:20], 'result': 'NOT emptied - ' + str(len(errors)) + ' error(s)'}
    s3.delete_bucket(Bucket=bucket)
    return {'result': 'deleted - ' + str(len(keys)) + ' object version(s) and delete marker(s), then the bucket'}


def purge_log_group(session, k, production, now):
    logs, name = session.client('logs'), k['physicalId']
    groups = logs.describe_log_groups(logGroupNamePrefix=name).get('logGroups', [])
    if not any(g.get('logGroupName') == name for g in groups):
        return {'result': 'skip - absent'}
    if not production:
        return {'result': 'synthetic - would delete the log group'}
    logs.delete_log_group(logGroupName=name)
    return {'result': 'deleted'}


def manual_snapshots(rds, **query):
    return [s['DBClusterSnapshotIdentifier'] for s in rds.describe_db_cluster_snapshots(**query).get('DBClusterSnapshots', [])
            if s.get('SnapshotType', 'manual') == 'manual' and s.get('Status') != 'deleting']


def delete_snapshots(rds, snaps, production):
    if not snaps:
        return {'result': 'skip - no snapshot'}
    if not production:
        return {'snapshots': snaps, 'result': 'synthetic - would delete ' + str(len(snaps)) + ' snapshot(s)'}
    for s in snaps:
        rds.delete_db_cluster_snapshot(DBClusterSnapshotIdentifier=s)
    return {'snapshots': snaps, 'result': 'deleted ' + str(len(snaps)) + ' snapshot(s)'}


def purge_cluster_snapshots(session, k, production, now):
    """The final snapshot a deleted cluster left (DeletionPolicy Snapshot) is a manual one; automated ones go with it."""
    rds = session.client('rds')
    return delete_snapshots(rds, manual_snapshots(rds, DBClusterIdentifier=k['physicalId']), production)


def purge_snapshot(session, k, production, now):
    rds = session.client('rds')
    try:
        snaps = manual_snapshots(rds, DBClusterSnapshotIdentifier=k['physicalId'])
    except ClientError as e:
        if error_code(e) == 'DBClusterSnapshotNotFoundFault':
            return {'result': 'skip - absent'}
        raise
    return delete_snapshots(rds, snaps, production)


def purge_kms_key(session, k, production, keep_reason, residual=False):
    kms, key = session.client('kms'), k['physicalId']
    try:
        state = kms.describe_key(KeyId=key)['KeyMetadata']['KeyState']
    except ClientError as e:
        if error_code(e) in ABSENT_CODES:
            return {'result': 'skip - absent'}
        raise
    if state in ('PendingDeletion', 'PendingReplicaDeletion'):
        return {'result': 'skip - already scheduled for deletion'}
    if keep_reason:
        # kept for a residual bucket it may encrypt, it is part of that residual charge
        return {'result': 'kept - ' + keep_reason, 'residual': residual}
    if not production:
        return {'result': 'synthetic - would schedule its deletion in ' + str(KMS_PENDING_DAYS) + ' days'}
    kms.schedule_key_deletion(KeyId=key, PendingWindowInDays=KMS_PENDING_DAYS)
    return {'result': 'deletion scheduled in ' + str(KMS_PENDING_DAYS) + ' days - a key pending deletion is not charged'}


PURGES = {'AWS::S3::Bucket': purge_bucket, 'AWS::Logs::LogGroup': purge_log_group,
          'AWS::RDS::DBCluster': purge_cluster_snapshots, 'AWS::RDS::DBClusterSnapshot': purge_snapshot}


def leftover_of_arn(arn, region):
    """(type, physical id) of a tagged resource purge-leftovers can delete, or None - only in the deployment's region
    (a bucket's ARN names none)."""
    parts = arn.split(':', 5)
    if len(parts) < 6 or parts[3] not in ('', region):
        return None
    service, resource = parts[2], parts[5]
    if service == 's3' and '/' not in resource:
        return 'AWS::S3::Bucket', resource
    if service == 'logs' and resource.startswith('log-group:'):
        return 'AWS::Logs::LogGroup', resource[len('log-group:'):].removesuffix(':*')
    if service == 'kms' and resource.startswith('key/'):
        return 'AWS::KMS::Key', resource[len('key/'):]
    if service == 'rds' and resource.startswith('cluster-snapshot:'):
        return 'AWS::RDS::DBClusterSnapshot', resource[len('cluster-snapshot:'):]
    return None


def tagged_leftovers(hits, region, known):
    """Leftovers the plan did not record - left by an earlier run of the stopping flow, whose stacks are gone."""
    out = []
    for hit in hits:
        found = leftover_of_arn(hit['arn'], region)
        if found is None or found in known:
            continue
        known = known | {found}
        out.append({'stack': hit['tags'].get('aws:cloudformation:stack-name'),
                    'logicalId': hit['tags'].get('aws:cloudformation:logical-id'),
                    'type': found[0], 'policy': 'tagged', 'physicalId': found[1], 'arn': hit['arn']})
    return out


def step_purge_leftovers(session, ctx, production, now=None):
    if not ctx.get('zeroSpend'):
        raise ValueError('purge-leftovers runs only with meta scope = ' + ZERO_SPEND)
    plan = ctx.get('plan')
    if not plan or 'stacks' not in plan:
        raise ValueError('purge-leftovers needs the plan step\'s report as its plan input')
    now = now or datetime.now(timezone.utc)
    recorded = [dict(k, stack=s['name']) for s in plan['stacks'] for k in (s.get('kept') or [])]
    known = frozenset((k['type'], k.get('physicalId')) for k in recorded)
    leftovers = recorded + tagged_leftovers(tagged_resources(session, ctx['deployment']), session.region_name, known)

    def attempt(k, purge):
        if not k.get('physicalId'):
            return dict(k, result='skip - never created, no physical id')
        try:
            return dict(k, **purge(k))
        except ClientError as e:
            return dict(k, failed=True, result='FAILED ' + error_code(e) + ': ' + str(e.response.get('Error', {}).get('Message')))

    items = []
    for k in leftovers:
        if k['type'] == 'AWS::KMS::Key':
            continue
        purge = PURGES.get(k['type'])
        items.append(attempt(k, lambda x: purge(session, x, production, now)) if purge
                     else dict(k, unhandled=True, result='not handled - ' + str(k['type']) + ' is reported, not deleted'))
    residual = [i for i in items if i.get('residual')]
    any_failed = any(i.get('failed') for i in items)

    def keep_reason(key):
        """A key is scheduled only once nothing it may protect is left: a key of the stack a residual bucket came
        from may encrypt it, and after a failed purge nothing is known for sure."""
        mine = [str(i['physicalId']) for i in residual if i.get('stack') == key.get('stack')]
        if mine:
            return 'the residual ' + ', '.join(mine) + ' may be encrypted with it', True
        return ('a purge before it failed', False) if any_failed else (None, False)

    items += [attempt(k, lambda x: purge_kms_key(session, x, production, *keep_reason(x)))
              for k in leftovers if k['type'] == 'AWS::KMS::Key']
    residual = [i for i in items if i.get('residual')]
    failed = [i for i in items if i.get('failed')]
    unhandled = [i for i in items if i.get('unhandled')]
    if not items:
        result = 'nothing to purge - no leftover recorded or tagged'
    else:
        result = (('FAILED: ' + str(len(failed)) + ' of ' + str(len(items)) if failed else
                   ('synthetic - ' if not production else '') + str(len(items)) + ' leftover(s) handled')
                  + (', residual: ' + str(len(residual)) if residual else '')
                  + (', not handled: ' + str(len(unhandled)) if unhandled else ''))
    return {'items': items, 'result': result}, 1 if (production and failed) else 0


# ---------------------------------------------------------------------------------------------------
# ZERO SPEND: billing-sweep (read-only)

def pages(client, operation, key, **query):
    for page in client.get_paginator(operation).paginate(**query):
        yield from page.get(key, [])


def name_tag(tags):
    return next((t['Value'] for t in tags or [] if t.get('Key') == 'Name'), None)


def kms_customer_keys(session):
    kms, out = session.client('kms'), []
    for key in pages(kms, 'list_keys', 'Keys'):
        meta = kms.describe_key(KeyId=key['KeyId'])['KeyMetadata']
        if meta.get('KeyManager') != 'CUSTOMER' or meta.get('KeyState') in ('PendingDeletion', 'PendingReplicaDeletion'):
            continue
        tags = {t['TagKey']: t['TagValue'] for t in kms.list_resource_tags(KeyId=key['KeyId']).get('Tags', [])}
        out.append({'type': 'KMS key', 'id': key['KeyId'], 'deployment': tags.get('Deployment')})
    return out


def ecs_busy_clusters(session):
    ecs = session.client('ecs')
    arns = list(pages(ecs, 'list_clusters', 'clusterArns'))
    out = []
    for i in range(0, len(arns), 100):
        for c in ecs.describe_clusters(clusters=arns[i:i + 100]).get('clusters', []):
            if c.get('runningTasksCount', 0) or c.get('activeServicesCount', 0) or c.get('pendingTasksCount', 0):
                out.append({'type': 'ECS cluster with tasks', 'id': c['clusterName']})
    return out


def billable_readers(session):
    """(what, reader): each reader lists what bills while it exists - {'type', 'id', 'name'?, 'deployment'?}.
    Regional ones in the deployment's region; CloudFront, Route 53 and S3 are global."""
    c = session.client
    g = lambda name: session.client(name, region_name=GLOBAL_TAG_REGION)
    return [
        ('EC2 instances', lambda: [{'type': 'EC2 instance', 'id': i['InstanceId'], 'name': name_tag(i.get('Tags'))}
                                   for r in pages(c('ec2'), 'describe_instances', 'Reservations', Filters=[
                                       {'Name': 'instance-state-name', 'Values': ['pending', 'running', 'stopping', 'stopped']}])
                                   for i in r.get('Instances', [])]),
        ('EBS volumes', lambda: [{'type': 'EBS volume', 'id': v['VolumeId'], 'name': name_tag(v.get('Tags'))}
                                 for v in pages(c('ec2'), 'describe_volumes', 'Volumes')]),
        ('EBS snapshots', lambda: [{'type': 'EBS snapshot', 'id': s['SnapshotId'], 'name': name_tag(s.get('Tags'))}
                                   for s in pages(c('ec2'), 'describe_snapshots', 'Snapshots', OwnerIds=['self'])]),
        ('Elastic IPs', lambda: [{'type': 'Elastic IP', 'id': a.get('AllocationId') or a.get('PublicIp'), 'name': name_tag(a.get('Tags'))}
                                 for a in c('ec2').describe_addresses().get('Addresses', [])]),
        ('NAT gateways', lambda: [{'type': 'NAT gateway', 'id': n['NatGatewayId'], 'name': name_tag(n.get('Tags'))}
                                  for n in pages(c('ec2'), 'describe_nat_gateways', 'NatGateways', Filters=[
                                      {'Name': 'state', 'Values': ['pending', 'available']}])]),
        ('VPC interface endpoints', lambda: [{'type': 'VPC endpoint', 'id': e['VpcEndpointId'], 'name': name_tag(e.get('Tags'))}
                                             for e in pages(c('ec2'), 'describe_vpc_endpoints', 'VpcEndpoints')
                                             if e.get('VpcEndpointType') != 'Gateway' and e.get('State') != 'deleted']),
        ('load balancers', lambda: [{'type': 'load balancer', 'id': lb['LoadBalancerName']}
                                    for lb in pages(c('elbv2'), 'describe_load_balancers', 'LoadBalancers')]),
        ('ECS clusters', lambda: ecs_busy_clusters(session)),
        ('RDS clusters', lambda: [{'type': 'RDS cluster', 'id': d['DBClusterIdentifier']}
                                  for d in pages(c('rds'), 'describe_db_clusters', 'DBClusters')]),
        ('RDS instances', lambda: [{'type': 'RDS instance', 'id': d['DBInstanceIdentifier']}
                                   for d in pages(c('rds'), 'describe_db_instances', 'DBInstances')]),
        ('RDS cluster snapshots', lambda: [{'type': 'RDS cluster snapshot', 'id': s['DBClusterSnapshotIdentifier']}
                                           for s in pages(c('rds'), 'describe_db_cluster_snapshots', 'DBClusterSnapshots',
                                                          SnapshotType='manual') if s.get('Status') != 'deleting']),
        ('RDS snapshots', lambda: [{'type': 'RDS snapshot', 'id': s['DBSnapshotIdentifier']}
                                   for s in pages(c('rds'), 'describe_db_snapshots', 'DBSnapshots', SnapshotType='manual')
                                   if s.get('Status') != 'deleting']),
        ('ECR repositories', lambda: [{'type': 'ECR repository', 'id': r['repositoryName']}
                                      for r in pages(c('ecr'), 'describe_repositories', 'repositories')]),
        ('secrets', lambda: [{'type': 'secret', 'id': s['Name']} for s in pages(c('secretsmanager'), 'list_secrets', 'SecretList')]),
        ('KMS keys', lambda: kms_customer_keys(session)),
        ('log groups with data', lambda: [{'type': 'log group', 'id': lg['logGroupName']}
                                          for lg in pages(c('logs'), 'describe_log_groups', 'logGroups')
                                          if lg.get('storedBytes', 0) > 0]),
        ('CloudFront distributions', lambda: [{'type': 'CloudFront distribution', 'id': d['Id'], 'name': d.get('Comment')}
                                              for p in g('cloudfront').get_paginator('list_distributions').paginate()
                                              for d in (p.get('DistributionList') or {}).get('Items', [])]),
        ('Route 53 hosted zones', lambda: [{'type': 'hosted zone', 'id': z['Name']}
                                           for z in pages(g('route53'), 'list_hosted_zones', 'HostedZones')]),
        ('S3 buckets', lambda: [{'type': 'S3 bucket', 'id': b['Name']} for b in g('s3').list_buckets().get('Buckets', [])]),
    ]


def of_deployment(item, deployment):
    if item.get('deployment') is not None:
        return item['deployment'] == deployment
    names = str(item.get('id')) + ' ' + str(item.get('name') or '')
    return ('mhdg-rg-' + deployment + '-') in names or ('/mhdg-rg/' + deployment + '/') in names


def sweep(readers, deployment):
    """Pure over its readers: what each found, split into the deployment's and the account's other resources; a kind
    the role may not read is listed as unreadable, never as empty."""
    out = {'deployment': [], 'other': [], 'unreadable': []}
    for what, reader in readers:
        try:
            found = reader()
        except ClientError as e:
            out['unreadable'].append({'what': what, 'error': error_code(e)})
            continue
        except BotoCoreError as e:
            out['unreadable'].append({'what': what, 'error': type(e).__name__})
            continue
        for item in found:
            out['deployment' if of_deployment(item, deployment) else 'other'].append(dict(item, what=what))
    return out


def cost_of_last_days(session, today=None, days=COST_DAYS):
    """Cost Explorer's daily unblended cost; it lags by about a day - a trend, not proof."""
    today = today or datetime.now(timezone.utc).date()
    answer = session.client('ce', region_name=GLOBAL_TAG_REGION).get_cost_and_usage(
        TimePeriod={'Start': (today - timedelta(days=days)).isoformat(), 'End': today.isoformat()},
        Granularity='DAILY', Metrics=['UnblendedCost'])
    return [{'date': r['TimePeriod']['Start'], 'amount': round(float(r['Total']['UnblendedCost']['Amount']), 4),
             'unit': r['Total']['UnblendedCost']['Unit']} for r in answer.get('ResultsByTime', [])]


def step_billing_sweep(session, ctx, production, readers=None, cost=None):
    if not ctx.get('zeroSpend'):
        raise ValueError('billing-sweep runs only with meta scope = ' + ZERO_SPEND)
    found = sweep(readers if readers is not None else billable_readers(session), ctx['deployment'])
    try:
        found['cost'] = cost() if cost is not None else cost_of_last_days(session)
    except (ClientError, BotoCoreError) as e:
        found['cost'] = None
        found['unreadable'].append({'what': 'Cost Explorer', 'error': error_code(e) if isinstance(e, ClientError) else type(e).__name__})
    mine, other, unreadable = found['deployment'], found['other'], found['unreadable']
    total = sum(d['amount'] for d in found['cost'] or [])
    found['result'] = ((str(len(mine)) + ' billable resource(s) of the deployment still exist' if mine
                        else 'nothing of the deployment bills')
                       + '; ' + str(len(other)) + ' other billable resource(s) in the account'
                       + ('; not readable: ' + ', '.join(u['what'] for u in unreadable) if unreadable else '')
                       + ('; cost of the last ' + str(len(found['cost'])) + ' day(s): ' + str(round(total, 2)) + ' '
                          + found['cost'][0]['unit'] if found['cost'] else ''))
    # read-only: verify judges it, so the summary is written in any case
    return found, 0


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
            # a snapshot being deleted is on its way out - purge-leftovers just asked for it
            ids = [s['DBClusterSnapshotIdentifier'] for s in snaps if s.get('Status') != 'deleting']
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


def classify_tag_hits(hits, storage_stack, expected, expected_arns=frozenset()):
    """kept: resources of the evidence stack (None in zero-spend: nothing is kept); expected: what a deleted stack was
    meant to leave, or what purge-leftovers handled; unexpected: the rest. The tagging index can lag a deletion by
    minutes, so an unexpected hit right after a run may already be gone."""
    out = {'kept': [], 'expected': [], 'unexpected': []}
    for hit in hits:
        stack = hit['tags'].get('aws:cloudformation:stack-name')
        logical_id = hit['tags'].get('aws:cloudformation:logical-id')
        if storage_stack is not None and stack == storage_stack:
            out['kept'].append(hit['arn'])
        elif (stack, logical_id) in expected or hit['arn'] in expected_arns:
            out['expected'].append(hit['arn'])
        else:
            out['unexpected'].append({'arn': hit['arn'], 'stack': stack, 'logicalId': logical_id})
    return out


def still_there(session, hit):
    """Whether a tagged hit is a resource that still exists. The tagging index lags a deletion and lists stacks too:
    a stack is judged by its own status in verify, and an ECS cluster can be asked directly - a deleted one stays
    visible as INACTIVE for a while and costs nothing. Anything else counts as there."""
    parts = hit['arn'].split(':', 5)
    if len(parts) < 6:
        return True
    if parts[2] == 'cloudformation':
        return False
    if parts[2] == 'ecs' and parts[5].startswith('cluster/'):
        try:
            clusters = session.client('ecs').describe_clusters(clusters=[hit['arn']]).get('clusters', [])
        except (ClientError, BotoCoreError):
            return True
        return any(c.get('status') != 'INACTIVE' for c in clusters)
    return True


def is_resolved(state):
    """A leftover that no longer charges: gone, never created, or a key pending deletion."""
    return (state in ('absent', 'no snapshot') or state.startswith('exists, PendingDeletion')
            or state.startswith('unknown - no physical id'))


def step_verify(session, ctx, production):
    plan = ctx.get('plan')
    if not plan or 'stacks' not in plan:
        raise ValueError('verify needs the plan step\'s report as its plan input')
    cf = session.client('cloudformation')
    deployment, zero = ctx['deployment'], ctx.get('zeroSpend', False)
    purged = (ctx.get('purge') or {}).get('items') or []
    residual = {(i.get('stack'), i.get('logicalId')) for i in purged if i.get('residual')}
    stacks, expected, not_gone, odd_skips, unresolved = [], set(), [], [], []
    for entry in plan['stacks']:
        status_now, _ = stack_summary(cf, entry['name'])
        item = {'name': entry['name'], 'statusBefore': entry['status'], 'statusNow': status_now}
        if entry['suffix'] != STORAGE or zero:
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
                if zero:
                    unresolved += [entry['name'] + '/' + k['logicalId'] + ': ' + k['state'] for k in item['leftovers']
                                   if not is_resolved(k['state']) and (entry['name'], k['logicalId']) not in residual]
        stacks.append(item)
    hits = [h for h in tagged_resources(session, deployment) if still_there(session, h)]
    tags = classify_tag_hits(hits, None if zero else stack_name(deployment, STORAGE),
                             expected, frozenset(i['arn'] for i in purged if i.get('arn')))
    billable = [b['type'] + ' ' + str(b['id']) for b in ((ctx.get('sweep') or {}).get('deployment') or [])] if zero else []
    clean = not not_gone and not odd_skips and not tags['unexpected'] and not unresolved and not billable
    if clean:
        result = ('clean - nothing of the deployment is left' + (', except the COMPLIANCE residual: '
                                                                  + ', '.join(s + '/' + str(l) for s, l in sorted(residual))
                                                                  if residual else '')
                  if zero else 'clean - every stack but storage is gone, and only the expected resources are left')
    else:
        result = ('still present: ' + str(not_gone) if not_gone else '') + \
                 (' unexpected DELETE_SKIPPED: ' + str(odd_skips) if odd_skips else '') + \
                 (' unexpected tagged resources: ' + str(len(tags['unexpected'])) if tags['unexpected'] else '') + \
                 (' leftovers still there: ' + str(unresolved) if unresolved else '') + \
                 (' billable resources of the deployment: ' + str(billable) if billable else '')
        result = ('synthetic - ' if not production else 'NOT clean - ') + result.strip()
    report = {'stacks': stacks, 'tagged': tags, 'result': result}
    if zero:
        report.update(unresolved=unresolved, billable=billable)
    return report, 0 if (clean or not production) else 1


STEPS = {
    'plan': step_plan,
    'empty-ui-bucket': step_empty_ui_bucket,
    'db-protection-off': step_db_protection_off,
    'delete-stack': step_delete_stack,
    'purge-leftovers': step_purge_leftovers,
    'billing-sweep': step_billing_sweep,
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

def deploy_role_session(credential, region, deploy_role, step):
    """The deploy role's session, assumed with the Vault credential - the only way run() reaches AWS."""
    return assume_role_session(credential_session(credential, region), deploy_role, 'mh-shutdown-' + step, SESSION_SECONDS)


def failure_report(step, ctx, region, production, error):
    """The report of a step that raised - written instead of the step's own report when on-failure = collect."""
    report = {'step': step, 'mode': 'production' if production else 'synthetic', 'deployment': ctx['deployment'],
              'region': region, 'result': 'FAILED: ' + type(error).__name__ + ': ' + str(error)}
    if ctx.get('stack'):
        report['stack'] = stack_name(ctx['deployment'], ctx['stack'])
    return report


def run(task, credential, make_session=None):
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
    scope = meta_value(metas, 'scope')
    if scope not in (None, ZERO_SPEND):
        raise ValueError("meta 'scope' must be absent or " + ZERO_SPEND + ', not ' + repr(scope))
    collect = meta_value(metas, 'on-failure')
    if collect not in (None, ON_FAILURE_COLLECT):
        raise ValueError("meta 'on-failure' must be absent or " + ON_FAILURE_COLLECT + ', not ' + repr(collect))
    collect = collect == ON_FAILURE_COLLECT
    plan = json.loads(required('plan')) if step in ('verify', 'purge-leftovers') else None

    def optional_json(role):
        if meta_value(metas, 'variable-for-' + role) is None:
            return None
        text = read_input(task, role)
        return json.loads(text) if text and text.strip() else None

    report_target = output_target(task, 'report')
    if credential is None:
        raise ValueError('no credential was handed over: the Function descriptor must declare the Vault entry as '
                         'api.keyCode, but the params file carries no secretPort / checkCode')

    ctx = {'deployment': deployment, 'cfnRoleArn': cfn_role, 'stack': meta_value(metas, 'stack'), 'plan': plan,
           'zeroSpend': scope == ZERO_SPEND, 'purge': optional_json('purge'), 'sweep': optional_json('sweep'),
           'log': print}
    try:
        session = (make_session or deploy_role_session)(credential, region, deploy_role, step)
        report, code = execute_step(step, session, ctx, production)
    except (ValueError, RuntimeError, OSError, ClientError, BotoCoreError) as e:
        if not collect:
            raise
        print('FAILED: ' + type(e).__name__ + ': ' + str(e))
        report, code = failure_report(step, ctx, region, production, e), 1
    if code != 0 and collect:
        report['failed'] = True
        print('on-failure = collect: the failure is in the report, the flow goes on - its last step fails the run')
        code = 0
    write_text(report_target, json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return code


def manual(argv):
    import argparse
    import boto3

    parser = argparse.ArgumentParser(prog='aws_shutdown.py')
    for flag in ('--profile', '--region', '--deployment', '--deploy-role-arn', '--cfn-role-arn', '--step'):
        parser.add_argument(flag, required=True)
    parser.add_argument('--stack')
    parser.add_argument('--plan', help='path to the plan step\'s report (verify, purge-leftovers)')
    parser.add_argument('--purge', help='path to the purge-leftovers report (verify, zero-spend)')
    parser.add_argument('--sweep', help='path to the billing-sweep report (verify, zero-spend)')
    parser.add_argument('--zero-spend', action='store_true', help='scope zero-spend')
    parser.add_argument('--execute', action='store_true', help='production: change the account')
    args = parser.parse_args(argv)

    def load(path):
        if not path:
            return None
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)

    base = boto3.Session(profile_name=args.profile, region_name=args.region)
    session = assume_role_session(base, args.deploy_role_arn, 'mh-shutdown-' + args.step, SESSION_SECONDS)
    ctx = {'deployment': check_deployment(args.deployment), 'cfnRoleArn': args.cfn_role_arn, 'stack': args.stack,
           'plan': load(args.plan), 'purge': load(args.purge), 'sweep': load(args.sweep), 'zeroSpend': args.zero_spend,
           'log': print}
    report, code = execute_step(args.step, session, ctx, args.execute)
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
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
