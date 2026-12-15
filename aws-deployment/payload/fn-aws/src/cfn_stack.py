# One CloudFormation stack, driven by state: read what is there, then act. Everything takes a boto3 CloudFormation
# client (or anything with the same methods), so the tests pass a fake.
#
# A missing stack is found by listing, not by describing: describe_stacks answers a missing name with an error
# whose only marker is its message text.

import time

from botocore.exceptions import WaiterError

TEMPLATE_BODY_LIMIT = 51_200

LIVE_STATUSES = [
    'CREATE_IN_PROGRESS', 'CREATE_FAILED', 'CREATE_COMPLETE', 'ROLLBACK_IN_PROGRESS', 'ROLLBACK_FAILED',
    'ROLLBACK_COMPLETE', 'DELETE_IN_PROGRESS', 'DELETE_FAILED', 'UPDATE_IN_PROGRESS',
    'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS', 'UPDATE_COMPLETE', 'UPDATE_FAILED', 'UPDATE_ROLLBACK_IN_PROGRESS',
    'UPDATE_ROLLBACK_FAILED', 'UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS', 'UPDATE_ROLLBACK_COMPLETE',
    'REVIEW_IN_PROGRESS', 'IMPORT_IN_PROGRESS', 'IMPORT_COMPLETE', 'IMPORT_ROLLBACK_IN_PROGRESS',
    'IMPORT_ROLLBACK_FAILED', 'IMPORT_ROLLBACK_COMPLETE']

# The status an executed change set ends in when it went through.
COMPLETE = {'CREATE': 'CREATE_COMPLETE', 'UPDATE': 'UPDATE_COMPLETE'}

# Statuses an UPDATE change set is accepted in.
UPDATABLE = {'CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE', 'IMPORT_COMPLETE',
             'IMPORT_ROLLBACK_COMPLETE'}


def stack_summary(cf, stack_name):
    """(status, stack id) of the live stack with this name, or (None, None)."""
    for page in cf.get_paginator('list_stacks').paginate(StackStatusFilter=LIVE_STATUSES):
        for summary in page.get('StackSummaries', []):
            if summary['StackName'] == stack_name:
                return summary['StackStatus'], summary.get('StackId')
    return None, None


def stack_status(cf, stack_name):
    """The stack's status, or None when no live stack has the name."""
    return stack_summary(cf, stack_name)[0]


def status_by_id(cf, stack_id):
    """The status of a stack by its id - which still answers once the stack is deleted (DELETE_COMPLETE), where a
    name no longer does."""
    return cf.describe_stacks(StackName=stack_id)['Stacks'][0]['StackStatus']


def stack_parameters(cf, stack_ref):
    stacks = cf.describe_stacks(StackName=stack_ref).get('Stacks', [])
    return {p['ParameterKey']: p.get('ParameterValue') for p in (stacks[0].get('Parameters', []) if stacks else [])}


def wait_for(cf, waiter_name, stack_ref, wait_config):
    """True when the waiter reached its success state; False when it hit a failure state or gave up."""
    try:
        cf.get_waiter(waiter_name).wait(StackName=stack_ref, WaiterConfig=wait_config)
        return True
    except WaiterError:
        return False


def change_set_type(stack_name, status):
    """CREATE for a missing stack (and for one a failed CREATE change set left in REVIEW_IN_PROGRESS), UPDATE for one
    that accepts updates; any other state needs a person first."""
    if status is None or status == 'REVIEW_IN_PROGRESS':
        return 'CREATE'
    if status in UPDATABLE:
        return 'UPDATE'
    hint = ' - delete the stack, then run again' if status == 'ROLLBACK_COMPLETE' else ''
    raise RuntimeError('stack ' + stack_name + ' is ' + status + ', which takes neither a CREATE nor an UPDATE change set'
                       + hint)


def check_body_size(template_body):
    size = len(template_body.encode('utf-8'))
    if size > TEMPLATE_BODY_LIMIT:
        raise ValueError('the template is ' + str(size) + ' bytes, over the ' + str(TEMPLATE_BODY_LIMIT)
                         + '-byte TemplateBody limit; this Function passes templates inline only')


def template_plan(cf, template_body):
    """What the template declares, read without creating anything."""
    check_body_size(template_body)
    summary = cf.get_template_summary(TemplateBody=template_body)
    return {
        'description': summary.get('Description'),
        'resourceTypes': list(summary.get('ResourceTypes', [])),
        'resources': {r['ResourceType']: list(r.get('LogicalResourceIds', []))
                      for r in summary.get('ResourceIdentifierSummaries', [])},
        'capabilities': list(summary.get('Capabilities', [])),
        'parameters': [p['ParameterKey'] for p in summary.get('Parameters', [])],
    }


def describe_change_set(cf, stack_name, name):
    """The change set with every page of its Changes."""
    first = cf.describe_change_set(StackName=stack_name, ChangeSetName=name)
    changes = list(first.get('Changes', []))
    token = first.get('NextToken')
    while token:
        page = cf.describe_change_set(StackName=stack_name, ChangeSetName=name, NextToken=token)
        changes.extend(page.get('Changes', []))
        token = page.get('NextToken')
    first['Changes'] = changes
    return first


def create_change_set(cf, stack_name, name, kind, template_body, capabilities, tags, wait_config, extra=None):
    """extra: further CreateChangeSet arguments - Parameters, RoleARN."""
    check_body_size(template_body)
    cf.create_change_set(StackName=stack_name, ChangeSetName=name, ChangeSetType=kind, TemplateBody=template_body,
                         Capabilities=capabilities, Tags=tags, **(extra or {}))
    try:
        cf.get_waiter('change_set_create_complete').wait(StackName=stack_name, ChangeSetName=name,
                                                         WaiterConfig=wait_config)
    except WaiterError:
        pass  # a FAILED change set is read below; its StatusReason says why
    return describe_change_set(cf, stack_name, name)


def no_changes(change_set):
    """True for the FAILED change set CloudFormation returns when the template changes nothing. There is no code for
    that case - its StatusReason text is the only marker."""
    reason = change_set.get('StatusReason') or ''
    return (change_set.get('Status') == 'FAILED' and not change_set.get('Changes')
            and "didn't contain changes" in reason)


def change_lines(change_set):
    lines = []
    for change in change_set.get('Changes', []):
        rc = change.get('ResourceChange', {})
        line = rc.get('Action', '?') + ' ' + rc.get('LogicalResourceId', '?') + ' (' + rc.get('ResourceType', '?') + ')'
        if rc.get('Replacement'):
            line += ' replacement=' + rc['Replacement']
        lines.append(line)
    return lines


def failed_events(cf, stack_name, limit=20):
    events = cf.describe_stack_events(StackName=stack_name).get('StackEvents', [])
    return [{'logicalId': e.get('LogicalResourceId'), 'status': e.get('ResourceStatus'),
             'reason': e.get('ResourceStatusReason')}
            for e in events if str(e.get('ResourceStatus', '')).endswith('FAILED')][:limit]


def wait_observing(cf, stack_name, kind, wait_config, observe, sleep=time.sleep):
    """The waiter's polling, with `observe` called at every round: for what can be read only while the stack is still
    in progress - a failed create rolls back and deletes it. (reached the COMPLETE status, the last status read)"""
    status = None
    for attempt in range(wait_config['MaxAttempts']):
        status = stack_status(cf, stack_name)
        observe()
        if status == COMPLETE[kind]:
            return True, status
        if status is None or not status.endswith('_IN_PROGRESS'):
            return False, status
        if attempt + 1 < wait_config['MaxAttempts']:
            sleep(wait_config['Delay'])
    return False, status


def execute_change_set(cf, stack_name, name, kind, wait_config, observe=None, sleep=time.sleep):
    """(ok, status after, failed events). A waiter that gives up is not ok: the status says whether the stack is still
    in progress or failed. With `observe`, the stack is polled here and `observe` is called at every round."""
    cf.execute_change_set(StackName=stack_name, ChangeSetName=name)
    if observe is not None:
        ok, after = wait_observing(cf, stack_name, kind, wait_config, observe, sleep)
        return (True, after, []) if ok else (False, after, failed_events(cf, stack_name))
    waiter = 'stack_create_complete' if kind == 'CREATE' else 'stack_update_complete'
    try:
        cf.get_waiter(waiter).wait(StackName=stack_name, WaiterConfig=wait_config)
        return True, stack_status(cf, stack_name), []
    except WaiterError:
        return False, stack_status(cf, stack_name), failed_events(cf, stack_name)


def stack_outputs(cf, stack_name):
    stacks = cf.describe_stacks(StackName=stack_name).get('Stacks', [])
    return {o['OutputKey']: o['OutputValue'] for o in (stacks[0].get('Outputs', []) if stacks else [])}
