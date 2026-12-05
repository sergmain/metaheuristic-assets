# A small in-memory AWS account for the shutdown steps: stacks, buckets and the describe calls the steps make. Writes
# change the account the way AWS would (a delete leaves DELETE_SKIPPED events for the kept resources) and are
# recorded, so a test can say what was - and was not - asked of AWS.

from botocore.exceptions import ClientError

ACCOUNT = '111122223333'
CFN_ROLE = 'arn:aws:iam::111122223333:role/mh-cfn'


def not_found(operation):
    return ClientError({'Error': {'Code': '404', 'Message': 'Not Found'}}, operation)


class Pages:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kwargs):
        return iter(self.pages(**kwargs))


class Waiter:
    def __init__(self, on_wait):
        self.on_wait = on_wait

    def wait(self, StackName, WaiterConfig=None):
        self.on_wait(StackName)


class Account:
    def __init__(self, region='us-west-1'):
        self.region = region
        self.stacks = {}      # stack id -> dict
        self.buckets = {}     # name -> list of {'Key', 'VersionId'}
        self.tagged = []      # {'arn', 'tags'}
        self.kms_keys = {}
        self.log_groups = set()
        self.snapshots = {}   # cluster id -> [snapshot ids]
        self.markers = {}     # bucket name -> list of delete markers {'Key', 'VersionId'}
        self.locks = {}       # bucket name -> default retention mode ('GOVERNANCE' | 'COMPLIANCE' | None = enabled, no rule)
        self.retention = {}   # (bucket, key, version id) -> (mode, retain-until datetime)
        self.now = None       # what 'now' is for retention checks
        self.ecs_clusters = {}  # cluster ARN -> status ('ACTIVE' | 'INACTIVE')
        self.writes = []

    def add_stack(self, name, status='CREATE_COMPLETE', template='Resources: {}', resources=None, outputs=None,
                  parameters=None):
        stack_id = 'arn:aws:cloudformation:' + self.region + ':' + ACCOUNT + ':stack/' + name + '/id-' + name
        self.stacks[stack_id] = {'name': name, 'id': stack_id, 'status': status, 'template': template,
                                 'resources': resources or {}, 'outputs': outputs or {},
                                 'parameters': parameters or {}, 'events': []}
        return stack_id

    def find(self, ref):
        if ref in self.stacks:
            return self.stacks[ref]
        for stack in self.stacks.values():
            if stack['name'] == ref and stack['status'] != 'DELETE_COMPLETE':
                return stack
        raise ClientError({'Error': {'Code': 'ValidationError', 'Message': 'Stack ' + ref + ' does not exist'}},
                          'DescribeStacks')


class FakeCloudFormation:
    def __init__(self, account):
        self.a = account

    def get_paginator(self, name):
        if name == 'list_stacks':
            return Pages(lambda **kw: [{'StackSummaries': [
                {'StackName': s['name'], 'StackId': s['id'], 'StackStatus': s['status']}
                for s in self.a.stacks.values() if s['status'] in kw['StackStatusFilter']]}])
        if name == 'describe_stack_events':
            return Pages(lambda **kw: [{'StackEvents': self.a.find(kw['StackName'])['events']}])
        raise AssertionError(name)

    def describe_stacks(self, StackName):
        s = self.a.find(StackName)
        return {'Stacks': [{'StackName': s['name'], 'StackId': s['id'], 'StackStatus': s['status'],
                            'Outputs': [{'OutputKey': k, 'OutputValue': v} for k, v in s['outputs'].items()],
                            'Parameters': [{'ParameterKey': k, 'ParameterValue': v}
                                           for k, v in s['parameters'].items()]}]}

    def get_template(self, StackName):
        return {'TemplateBody': self.a.find(StackName)['template']}

    def describe_stack_resources(self, StackName):
        return {'StackResources': [{'LogicalResourceId': k, 'PhysicalResourceId': v}
                                   for k, v in self.a.find(StackName)['resources'].items()]}

    def get_waiter(self, name):
        def finish(ref):
            s = self.a.find(ref)
            if name == 'stack_delete_complete' and s['status'] == 'DELETE_IN_PROGRESS':
                s['status'] = 'DELETE_COMPLETE'
            elif name == 'stack_update_complete' and s['status'] == 'UPDATE_IN_PROGRESS':
                s['status'] = 'UPDATE_COMPLETE'
        return Waiter(finish)

    def delete_stack(self, StackName, RoleARN):
        self.a.writes.append(('delete_stack', StackName, RoleARN))
        s = self.a.find(StackName)
        from cfn_template import kept_resources
        s['events'] = [{'LogicalResourceId': lid, 'ResourceStatus': 'DELETE_SKIPPED'}
                       for lid in kept_resources(s['template'])]
        s['status'] = 'DELETE_IN_PROGRESS'

    def update_stack(self, **kwargs):
        self.a.writes.append(('update_stack', kwargs))
        s = self.a.find(kwargs['StackName'])
        for p in kwargs['Parameters']:
            if 'ParameterValue' in p:
                s['parameters'][p['ParameterKey']] = p['ParameterValue']
        s['status'] = 'UPDATE_IN_PROGRESS'

    def describe_stack_events(self, StackName):
        return {'StackEvents': self.a.find(StackName)['events']}


class FakeS3:
    def __init__(self, account):
        self.a = account

    def get_paginator(self, name):
        assert name == 'list_object_versions'
        return Pages(lambda **kw: [{'Versions': list(self.a.buckets[kw['Bucket']]),
                                    'DeleteMarkers': list(self.a.markers.get(kw['Bucket'], []))}])

    def delete_objects(self, Bucket, Delete, BypassGovernanceRetention=False):
        """As S3 does it: a version under unexpired retention stays and comes back as an error - COMPLIANCE always,
        GOVERNANCE unless the request bypasses it."""
        self.a.writes.append(('delete_objects', Bucket, len(Delete['Objects']), BypassGovernanceRetention))
        errors, gone = [], set()
        for o in Delete['Objects']:
            mode, until = self.a.retention.get((Bucket, o['Key'], o['VersionId']), (None, None))
            if until is not None and until > self.a.now and (mode == 'COMPLIANCE' or not BypassGovernanceRetention):
                errors.append({'Key': o['Key'], 'VersionId': o['VersionId'], 'Code': 'AccessDenied'})
            else:
                gone.add((o['Key'], o['VersionId']))
        self.a.buckets[Bucket] = [o for o in self.a.buckets[Bucket] if (o['Key'], o['VersionId']) not in gone]
        self.a.markers[Bucket] = [o for o in self.a.markers.get(Bucket, []) if (o['Key'], o['VersionId']) not in gone]
        return {'Errors': errors} if errors else {}

    def delete_bucket(self, Bucket):
        self.a.writes.append(('delete_bucket', Bucket))
        if self.a.buckets[Bucket] or self.a.markers.get(Bucket):
            raise ClientError({'Error': {'Code': 'BucketNotEmpty', 'Message': 'not empty'}}, 'DeleteBucket')
        del self.a.buckets[Bucket]

    def head_bucket(self, Bucket):
        if Bucket not in self.a.buckets:
            raise not_found('HeadBucket')

    def get_object_lock_configuration(self, Bucket):
        if Bucket not in self.a.locks:
            raise ClientError({'Error': {'Code': 'ObjectLockConfigurationNotFoundError', 'Message': 'none'}},
                              'GetObjectLockConfiguration')
        mode = self.a.locks[Bucket]
        cfg = {'ObjectLockEnabled': 'Enabled'}
        if mode:
            cfg['Rule'] = {'DefaultRetention': {'Mode': mode, 'Days': 30}}
        return {'ObjectLockConfiguration': cfg}

    def get_object_retention(self, Bucket, Key, VersionId):
        found = self.a.retention.get((Bucket, Key, VersionId))
        if found is None:
            raise ClientError({'Error': {'Code': 'NoSuchObjectLockConfiguration', 'Message': 'none'}}, 'GetObjectRetention')
        return {'Retention': {'Mode': found[0], 'RetainUntilDate': found[1]}}


class FakeKms:
    def __init__(self, account):
        self.a = account

    def describe_key(self, KeyId):
        if KeyId not in self.a.kms_keys:
            raise ClientError({'Error': {'Code': 'NotFoundException', 'Message': 'no key'}}, 'DescribeKey')
        return {'KeyMetadata': {'KeyState': self.a.kms_keys[KeyId]}}

    def schedule_key_deletion(self, KeyId, PendingWindowInDays):
        self.a.writes.append(('schedule_key_deletion', KeyId, PendingWindowInDays))
        self.a.kms_keys[KeyId] = 'PendingDeletion'


class FakeLogs:
    def __init__(self, account):
        self.a = account

    def describe_log_groups(self, logGroupNamePrefix):
        return {'logGroups': [{'logGroupName': g} for g in self.a.log_groups if g.startswith(logGroupNamePrefix)]}

    def delete_log_group(self, logGroupName):
        self.a.writes.append(('delete_log_group', logGroupName))
        self.a.log_groups.discard(logGroupName)


class FakeRds:
    def __init__(self, account):
        self.a = account

    def describe_db_cluster_snapshots(self, DBClusterIdentifier=None, DBClusterSnapshotIdentifier=None):
        if DBClusterSnapshotIdentifier is not None:
            hits = [s for ids in self.a.snapshots.values() for s in ids if s == DBClusterSnapshotIdentifier]
            if not hits:
                raise ClientError({'Error': {'Code': 'DBClusterSnapshotNotFoundFault', 'Message': 'none'}},
                                  'DescribeDBClusterSnapshots')
            return {'DBClusterSnapshots': [{'DBClusterSnapshotIdentifier': s, 'SnapshotType': 'manual'} for s in hits]}
        return {'DBClusterSnapshots': [{'DBClusterSnapshotIdentifier': s, 'SnapshotType': 'manual'}
                                       for s in self.a.snapshots.get(DBClusterIdentifier, [])]}

    def delete_db_cluster_snapshot(self, DBClusterSnapshotIdentifier):
        self.a.writes.append(('delete_db_cluster_snapshot', DBClusterSnapshotIdentifier))
        for cluster, ids in self.a.snapshots.items():
            self.a.snapshots[cluster] = [s for s in ids if s != DBClusterSnapshotIdentifier]


class FakeEcs:
    def __init__(self, account):
        self.a = account

    def describe_clusters(self, clusters):
        return {'clusters': [{'clusterArn': c, 'status': self.a.ecs_clusters[c]} for c in clusters if c in self.a.ecs_clusters]}


class FakeTagging:
    def __init__(self, account, region):
        self.a, self.region = account, region

    def get_paginator(self, name):
        assert name == 'get_resources'
        return Pages(lambda **kw: [{'ResourceTagMappingList': [
            {'ResourceARN': h['arn'], 'Tags': [{'Key': k, 'Value': v} for k, v in h['tags'].items()]}
            for h in self.a.tagged if h.get('region', self.a.region) == self.region]}])


class FakeSts:
    def get_caller_identity(self):
        return {'Account': ACCOUNT, 'Arn': 'arn:aws:sts::' + ACCOUNT + ':assumed-role/mh-deploy/mh-shutdown-test'}


class AccountSession:
    def __init__(self, account):
        self.a = account
        self.region_name = account.region

    def client(self, name, region_name=None):
        if name == 'resourcegroupstaggingapi':
            return FakeTagging(self.a, region_name or self.region_name)
        return {'cloudformation': FakeCloudFormation, 's3': FakeS3, 'kms': FakeKms, 'logs': FakeLogs, 'rds': FakeRds,
                'ecs': FakeEcs, 'sts': lambda a: FakeSts()}[name](self.a)
