import json
from datetime import date, datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from aws_shutdown import (execute_step, leftover_of_arn, step_billing_sweep, step_purge_leftovers, sweep)
from aws_shutdown_summary import summarize
from fakes_shutdown import CFN_ROLE, Account, AccountSession

DEP = 'dev'
EVIDENCE = 'mhdg-rg-dev-111122223333-us-west-1'
STORAGE_TEMPLATE = """
Resources:
  EvidenceKey:
    Type: AWS::KMS::Key
    DeletionPolicy: Retain
  Evidence:
    Type: AWS::S3::Bucket
    DeletionPolicy: Retain
  DenyRetentionWeakening:
    Type: AWS::S3::BucketPolicy
"""
DB_TEMPLATE = """
Resources:
  DbKey:
    Type: AWS::KMS::Key
    DeletionPolicy: Retain
  Cluster:
    Type: AWS::RDS::DBCluster
    DeletionPolicy: Snapshot
  Writer:
    Type: AWS::RDS::DBInstance
    DeletionPolicy: Delete
"""
SERVICE_TEMPLATE = """
Resources:
  DispatcherLogs:
    Type: AWS::Logs::LogGroup
    DeletionPolicy: Retain
"""
SINGLE_TEMPLATE = """
Resources:
  DbCluster:
    Type: AWS::RDS::DBCluster
    DeletionPolicy: Snapshot
  LogGroup:
    Type: AWS::Logs::LogGroup
    DeletionPolicy: Delete
"""
NO_COST = lambda: [{'date': '2026-12-03', 'amount': 0.0, 'unit': 'USD'}]


def deployed_account(evidence_mode='GOVERNANCE'):
    """A whole RG deployment whose stacks leave what their DeletionPolicy says, the cluster with its final snapshot."""
    a = Account()
    a.now = datetime.now(timezone.utc)
    a.add_stack('mhdg-rg-dev-storage', template=STORAGE_TEMPLATE,
                resources={'EvidenceKey': 'key-evidence', 'Evidence': EVIDENCE, 'DenyRetentionWeakening': 'policy'})
    a.buckets[EVIDENCE] = [{'Key': 'e/1.json', 'VersionId': 'v1'}, {'Key': 'e/2.json', 'VersionId': 'v2'}]
    a.markers[EVIDENCE] = [{'Key': 'e/0.json', 'VersionId': 'm1'}]
    a.locks[EVIDENCE] = evidence_mode
    until = a.now + timedelta(days=10)
    a.retention[(EVIDENCE, 'e/1.json', 'v1')] = (evidence_mode, until)
    a.retention[(EVIDENCE, 'e/2.json', 'v2')] = (evidence_mode, until)
    a.kms_keys['key-evidence'] = 'Enabled'
    a.add_stack('mhdg-rg-dev-network')
    a.add_stack('mhdg-rg-dev-database', template=DB_TEMPLATE, parameters={'DeletionProtection': 'false'},
                resources={'DbKey': 'key-db', 'Cluster': 'mhdg-rg-dev-cluster', 'Writer': 'writer-1'})
    a.kms_keys['key-db'] = 'Enabled'
    a.snapshots['mhdg-rg-dev-cluster'] = ['mhdg-rg-dev-final']
    a.add_stack('mhdg-rg-dev-service', template=SERVICE_TEMPLATE, resources={'DispatcherLogs': '/mhdg-rg/dev/dispatcher'})
    a.log_groups.add('/mhdg-rg/dev/dispatcher')
    return a


def step(account, name, production, stack=None, **ctx):
    lines = []
    full = {'deployment': DEP, 'cfnRoleArn': CFN_ROLE, 'stack': stack, 'zeroSpend': True, 'log': lines.append}
    full.update(ctx)
    return execute_step(name, AccountSession(account), full, production)


def as_input(report):
    """What the next Task reads: the report after its trip through a JSON Variable."""
    return json.loads(json.dumps(report, default=str))


def zero_spend(account, production):
    plan, _ = step(account, 'plan', production)
    reports = [step(account, 'empty-ui-bucket', production)]
    for suffix in ('single', 'ui', 'service'):
        reports.append(step(account, 'delete-stack', production, suffix))
    reports.append(step(account, 'db-protection-off', production))
    for suffix in ('database', 'network', 'storage'):
        reports.append(step(account, 'delete-stack', production, suffix))
    purge, purge_code = step(account, 'purge-leftovers', production, plan=as_input(plan))
    lines = []
    sweep_report, _ = step_billing_sweep(None, {'deployment': DEP, 'zeroSpend': True, 'log': lines.append}, production,
                                         readers=[], cost=NO_COST)
    verify = step(account, 'verify', production, plan=as_input(plan), purge=as_input(purge), sweep=as_input(sweep_report))
    return plan, reports, (purge, purge_code), sweep_report, verify


def by_id(purge):
    return {i['physicalId']: i for i in purge['items']}


# --- GOVERNANCE evidence: everything goes ----------------------------------------------------------------------------

def test_zero_spend_deletes_storage_and_purges_every_leftover():
    a = deployed_account('GOVERNANCE')
    plan, reports, (purge, purge_code), _, (verify, verify_code) = zero_spend(a, production=True)
    storage = next(s for s in plan['stacks'] if s['suffix'] == 'storage')
    assert storage['action'] == 'delete'
    evidence = next(k for k in storage['kept'] if k['logicalId'] == 'Evidence')
    assert evidence['objectLock'] == 'GOVERNANCE' and evidence['objectVersions'] == 2 and evidence['deleteMarkers'] == 1
    assert all(c == 0 for _, c in reports) and purge_code == 0
    assert all(s['status'] == 'DELETE_COMPLETE' for s in a.stacks.values())
    assert EVIDENCE not in a.buckets
    assert ('delete_objects', EVIDENCE, 3, True) in a.writes
    assert a.log_groups == set() and a.snapshots['mhdg-rg-dev-cluster'] == []
    assert a.kms_keys == {'key-evidence': 'PendingDeletion', 'key-db': 'PendingDeletion'}
    # keys are scheduled after what they protect is gone
    order = [w[0] for w in a.writes]
    assert order.index('delete_bucket') < order.index('schedule_key_deletion')
    assert verify_code == 0 and verify['result'] == 'clean - nothing of the deployment is left'


def test_a_second_zero_spend_run_finds_nothing_and_changes_nothing():
    a = deployed_account('GOVERNANCE')
    zero_spend(a, production=True)
    writes = list(a.writes)
    plan, reports, (purge, _), _, (verify, code) = zero_spend(a, production=True)
    assert plan['result'] == 'nothing to shut down - no stack of the deployment exists'
    assert purge['result'] == 'nothing to purge - no leftover recorded or tagged'
    assert code == 0 and verify['result'].startswith('clean') and a.writes == writes


# --- COMPLIANCE evidence: the residual ---------------------------------------------------------------------------------

def test_compliance_evidence_is_the_residual_and_its_key_stays_while_the_rest_goes():
    a = deployed_account('COMPLIANCE')
    _, _, (purge, purge_code), _, (verify, verify_code) = zero_spend(a, production=True)
    items = by_id(purge)
    assert items[EVIDENCE]['residual'] and items[EVIDENCE]['result'].startswith('residual - COMPLIANCE retention until')
    assert EVIDENCE in a.buckets and not any(w[0] == 'delete_objects' and w[1] == EVIDENCE for w in a.writes)
    # the evidence key may encrypt the residual; the database key protects nothing that is left
    assert a.kms_keys == {'key-evidence': 'Enabled', 'key-db': 'PendingDeletion'}
    assert items['key-evidence']['result'].startswith('kept - the residual ' + EVIDENCE)
    assert a.log_groups == set() and a.snapshots['mhdg-rg-dev-cluster'] == []
    assert purge_code == 0 and verify_code == 0
    assert verify['result'].startswith('clean - nothing of the deployment is left, except the COMPLIANCE residual')


def test_compliance_whose_retention_has_ended_is_deleted_like_any_bucket():
    a = deployed_account('COMPLIANCE')
    for key in list(a.retention):
        a.retention[key] = ('COMPLIANCE', a.now - timedelta(days=1))
    _, _, (purge, _), _, (verify, _) = zero_spend(a, production=True)
    assert EVIDENCE not in a.buckets and verify['result'] == 'clean - nothing of the deployment is left'


# --- synthetic ------------------------------------------------------------------------------------------------------

def test_synthetic_zero_spend_reads_everything_and_changes_nothing():
    a = deployed_account('GOVERNANCE')
    _, reports, (purge, code), _, (verify, verify_code) = zero_spend(a, production=False)
    assert a.writes == []
    assert by_id(purge)[EVIDENCE]['result'] == 'synthetic - would delete 2 object version(s), 1 delete marker(s) and the bucket'
    assert by_id(purge)['key-db']['result'] == 'synthetic - would schedule its deletion in 7 days'
    assert code == 0 and verify_code == 0 and verify['result'].startswith('synthetic - still present')


# --- the failed first create: the account as it was on 2026-12-04 ---------------------------------------------------

def test_a_rolled_back_single_stack_is_deleted_and_its_never_created_cluster_is_skipped():
    a = Account()
    a.add_stack('mhdg-rg-dev-single', status='ROLLBACK_COMPLETE', template=SINGLE_TEMPLATE, resources={})
    plan, reports, (purge, purge_code), _, (verify, code) = zero_spend(a, production=True)
    assert plan['result'] == 'to delete: mhdg-rg-dev-single'
    assert ('delete_stack', 'mhdg-rg-dev-single', CFN_ROLE) in a.writes
    assert [i['result'] for i in purge['items']] == ['skip - never created, no physical id']
    assert purge_code == 0 and code == 0 and verify['result'] == 'clean - nothing of the deployment is left'


def test_verify_ignores_the_stack_itself_and_an_inactive_ecs_cluster_in_the_tag_index():
    # EC #16290 (2026-12-04): the tag index listed the rolled-back stack and its INACTIVE ECS cluster
    a = Account()
    a.add_stack('mhdg-rg-dev-single', status='ROLLBACK_COMPLETE', template=SINGLE_TEMPLATE, resources={})
    stack_arn = next(iter(a.stacks))
    cluster = 'arn:aws:ecs:us-west-1:111122223333:cluster/mhdg-rg-dev-single'
    single = {'Deployment': 'dev', 'aws:cloudformation:stack-name': 'mhdg-rg-dev-single', 'aws:cloudformation:logical-id': 'Cluster'}
    a.tagged += [{'arn': stack_arn, 'tags': {'Deployment': 'dev'}}, {'arn': cluster, 'tags': single}]
    a.ecs_clusters[cluster] = 'INACTIVE'
    _, _, _, _, (verify, code) = zero_spend(a, production=True)
    assert code == 0 and verify['tagged']['unexpected'] == [] and verify['result'].startswith('clean')
    a.ecs_clusters[cluster] = 'ACTIVE'
    _, _, _, _, (verify, code) = zero_spend(a, production=True)
    assert code == 1 and [u['arn'] for u in verify['tagged']['unexpected']] == [cluster]


# --- leftovers an earlier stopping run left, found by their tags ----------------------------------------------------

def test_a_tagged_leftover_without_its_stack_is_purged():
    a = Account()
    a.log_groups.add('/mhdg-rg/dev/dispatcher')
    a.tagged.append({'arn': 'arn:aws:logs:us-west-1:111122223333:log-group:/mhdg-rg/dev/dispatcher',
                     'tags': {'Deployment': 'dev', 'aws:cloudformation:stack-name': 'mhdg-rg-dev-service',
                              'aws:cloudformation:logical-id': 'DispatcherLogs'}})
    plan, _ = step(a, 'plan', True)
    purge, code = step(a, 'purge-leftovers', True, plan=as_input(plan))
    assert code == 0 and [i['result'] for i in purge['items']] == ['deleted'] and a.log_groups == set()


def test_leftover_of_arn_knows_the_purgeable_types_of_the_region_only():
    assert leftover_of_arn('arn:aws:s3:::mhdg-rg-dev-x', 'us-west-1') == ('AWS::S3::Bucket', 'mhdg-rg-dev-x')
    assert leftover_of_arn('arn:aws:logs:us-west-1:1:log-group:/mhdg-rg/dev/a:*', 'us-west-1') == \
        ('AWS::Logs::LogGroup', '/mhdg-rg/dev/a')
    assert leftover_of_arn('arn:aws:kms:us-west-1:1:key/abc', 'us-west-1') == ('AWS::KMS::Key', 'abc')
    assert leftover_of_arn('arn:aws:rds:us-west-1:1:cluster-snapshot:snap-1', 'us-west-1') == \
        ('AWS::RDS::DBClusterSnapshot', 'snap-1')
    assert leftover_of_arn('arn:aws:kms:us-east-1:1:key/abc', 'us-west-1') is None
    assert leftover_of_arn('arn:aws:ecs:us-west-1:1:cluster/c', 'us-west-1') is None


def test_purge_leftovers_belongs_to_zero_spend_only():
    with pytest.raises(ValueError, match='zero-spend'):
        step_purge_leftovers(AccountSession(Account()), {'deployment': DEP, 'plan': {'stacks': []}}, True)


# --- billing-sweep ------------------------------------------------------------------------------------------------------

def denied():
    raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'no'}}, 'DescribeInstances')


def test_sweep_splits_the_deployment_from_the_account_and_lists_what_it_may_not_read():
    found = sweep([('RDS clusters', lambda: [{'type': 'RDS cluster', 'id': 'mhdg-rg-dev-single-dbcluster-x'},
                                             {'type': 'RDS cluster', 'id': 'someone-elses'}]),
                   ('KMS keys', lambda: [{'type': 'KMS key', 'id': 'k1', 'deployment': 'dev'},
                                         {'type': 'KMS key', 'id': 'k2', 'deployment': None}]),
                   ('log groups with data', lambda: [{'type': 'log group', 'id': '/mhdg-rg/dev/single'}]),
                   ('EC2 instances', denied)], DEP)
    assert [b['id'] for b in found['deployment']] == ['mhdg-rg-dev-single-dbcluster-x', 'k1', '/mhdg-rg/dev/single']
    assert [b['id'] for b in found['other']] == ['someone-elses', 'k2']
    assert found['unreadable'] == [{'what': 'EC2 instances', 'error': 'AccessDenied'}]


def test_billing_sweep_only_reports_and_verify_judges_what_of_the_deployment_still_bills():
    lines = []
    report, code = step_billing_sweep(None, {'deployment': DEP, 'zeroSpend': True, 'log': lines.append}, True,
                                      readers=[('S3 buckets', lambda: [{'type': 'S3 bucket', 'id': 'mh-cfn-templates-1-us-west-1'}]),
                                               ('RDS clusters', lambda: [{'type': 'RDS cluster', 'id': 'mhdg-rg-dev-x'}])],
                                      cost=lambda: [{'date': '2026-12-03', 'amount': 0.12, 'unit': 'USD'},
                                                    {'date': '2026-12-04', 'amount': 0.03, 'unit': 'USD'}])
    assert code == 0
    assert report['result'] == ('1 billable resource(s) of the deployment still exist; 1 other billable resource(s) in '
                                'the account; cost of the last 2 day(s): 0.15 USD')
    a = Account()
    plan, _ = step(a, 'plan', True)
    verify, verify_code = step(a, 'verify', True, plan=as_input(plan), purge={'items': []}, sweep=as_input(report))
    assert verify_code == 1 and verify['billable'] == ['RDS cluster mhdg-rg-dev-x']


def test_cost_explorer_denied_is_unreadable_not_a_failure():
    def no_ce():
        raise ClientError({'Error': {'Code': 'AccessDeniedException', 'Message': 'no'}}, 'GetCostAndUsage')
    report, code = step_billing_sweep(None, {'deployment': DEP, 'zeroSpend': True}, True, readers=[], cost=no_ce)
    assert code == 0 and report['cost'] is None
    assert report['unreadable'] == [{'what': 'Cost Explorer', 'error': 'AccessDeniedException'}]


# --- the summary ------------------------------------------------------------------------------------------------------

def test_the_summary_names_the_residual_and_what_else_still_charges():
    a = deployed_account('COMPLIANCE')
    plan, reports, (purge, _), _, (verify, _) = zero_spend(a, production=True)
    lines = []
    sweep_report, _ = step_billing_sweep(None, {'deployment': DEP, 'zeroSpend': True, 'log': lines.append}, True,
                                         readers=[('S3 buckets', lambda: [{'type': 'S3 bucket', 'id': 'mh-cfn-templates-1-us-west-1'}])],
                                         cost=NO_COST)
    text = summarize([('shutdownPlan', as_input(plan)), ('purgeReport', as_input(purge)),
                      # execute_step names the step in every report; called directly, the sweep's report lacks it
                      ('sweepReport', as_input(dict(sweep_report, step='billing-sweep'))),
                      ('shutdownReport', as_input(verify))], 'AWS zero spend')
    assert 'Object Lock COMPLIANCE, 2 version(s)' in text
    assert 'mhdg-rg-dev-storage/Evidence (AWS::S3::Bucket ' + EVIDENCE + '): residual - COMPLIANCE' in text
    assert "still charging, not the deployment's: S3 bucket mh-cfn-templates-1-us-west-1" in text
    assert text.rstrip().endswith('except the COMPLIANCE residual: mhdg-rg-dev-storage/Evidence, mhdg-rg-dev-storage/EvidenceKey')
