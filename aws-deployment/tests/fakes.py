# Hand-written stand-ins for the boto3 clients the payload calls. They answer from fixed data and record every
# call that would change an account, so a test can say what was - and was not - asked of AWS.

from botocore.exceptions import WaiterError


class FakePaginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kwargs):
        return iter(self.pages)


class FakeWaiter:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def wait(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise WaiterError(name='fake', reason='fake failure', last_response={})


class FakeCloudFormation:
    """status: the stack's status before the run (None = absent); status_after: what list_stacks reports once a change
    set has been executed."""

    def __init__(self, stack_name='mh-deploy-iam', status=None, status_after='CREATE_COMPLETE', change_set=None,
                 outputs=None, summary=None, stack_waiter_fails=False, events=None, resources=None):
        self.stack_name = stack_name
        self.status = status
        self.status_after = status_after
        self.change_set = change_set if change_set is not None else {
            'Status': 'CREATE_COMPLETE',
            'Changes': [{'ResourceChange': {'Action': 'Add', 'LogicalResourceId': 'DeployRole',
                                            'ResourceType': 'AWS::IAM::Role'}}]}
        self.outputs = outputs if outputs is not None else {'DeployRoleArn': 'arn:aws:iam::111122223333:role/mh-deploy'}
        self.summary = summary if summary is not None else {
            'Description': 'test',
            'ResourceTypes': ['AWS::IAM::Role', 'AWS::IAM::User'],
            'ResourceIdentifierSummaries': [{'ResourceType': 'AWS::IAM::Role', 'LogicalResourceIds': ['DeployRole']}],
            'Capabilities': ['CAPABILITY_NAMED_IAM'],
            'Parameters': [{'ParameterKey': 'DeployerUserName'}]}
        self.stack_waiter = FakeWaiter(fail=stack_waiter_fails)
        self.events = events or []
        self.resources = resources or []
        self.writes = []

    # reads
    def get_paginator(self, name):
        assert name == 'list_stacks'
        summaries = [] if self.status is None else [{'StackName': self.stack_name, 'StackStatus': self.status}]
        return FakePaginator([{'StackSummaries': [{'StackName': 'other', 'StackStatus': 'CREATE_COMPLETE'}]},
                              {'StackSummaries': summaries}])

    def get_template_summary(self, **kwargs):
        return self.summary

    def describe_change_set(self, **kwargs):
        return dict(self.change_set)

    def describe_stacks(self, **kwargs):
        return {'Stacks': [{'StackName': self.stack_name,
                            'Outputs': [{'OutputKey': k, 'OutputValue': v} for k, v in self.outputs.items()]}]}

    def describe_stack_events(self, **kwargs):
        return {'StackEvents': self.events}

    def describe_stack_resources(self, **kwargs):
        return {'StackResources': self.resources}

    def get_waiter(self, name):
        return FakeWaiter() if name == 'change_set_create_complete' else self.stack_waiter

    # writes
    def create_change_set(self, **kwargs):
        self.writes.append(('create_change_set', kwargs))

    def execute_change_set(self, **kwargs):
        self.writes.append(('execute_change_set', kwargs))
        self.status = self.status_after

    def delete_change_set(self, **kwargs):
        self.writes.append(('delete_change_set', kwargs))


class FakeSts:
    def __init__(self, arn='arn:aws:iam::111122223333:user/bootstrap-admin'):
        self.arn = arn

    def get_caller_identity(self):
        return {'Account': '111122223333', 'Arn': self.arn}


class FakeSession:
    def __init__(self, cf, sts=None, region_name='us-east-1'):
        self.cf = cf
        self.sts = sts or FakeSts()
        self.region_name = region_name

    def client(self, name):
        return {'cloudformation': self.cf, 'sts': self.sts}[name]
