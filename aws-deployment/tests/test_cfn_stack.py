import pytest

from cfn_stack import (TEMPLATE_BODY_LIMIT, change_lines, change_set_type, check_body_size, no_changes,
                       stack_status, template_plan)
from fakes import FakeCloudFormation


def test_an_absent_stack_has_no_status():
    assert stack_status(FakeCloudFormation(status=None), 'mh-deploy-iam') is None


def test_the_status_is_found_on_any_page():
    assert stack_status(FakeCloudFormation(status='UPDATE_COMPLETE'), 'mh-deploy-iam') == 'UPDATE_COMPLETE'


@pytest.mark.parametrize('status,kind', [(None, 'CREATE'), ('REVIEW_IN_PROGRESS', 'CREATE'),
                                         ('CREATE_COMPLETE', 'UPDATE'), ('UPDATE_COMPLETE', 'UPDATE'),
                                         ('UPDATE_ROLLBACK_COMPLETE', 'UPDATE')])
def test_the_change_set_type_follows_the_state(status, kind):
    assert change_set_type('s', status) == kind


@pytest.mark.parametrize('status', ['ROLLBACK_COMPLETE', 'CREATE_IN_PROGRESS', 'UPDATE_ROLLBACK_FAILED',
                                    'DELETE_FAILED'])
def test_a_state_no_change_set_fits_stops_the_run(status):
    with pytest.raises(RuntimeError) as e:
        change_set_type('s', status)
    assert status in str(e.value)


def test_rollback_complete_says_to_delete_the_stack():
    with pytest.raises(RuntimeError) as e:
        change_set_type('s', 'ROLLBACK_COMPLETE')
    assert 'delete the stack' in str(e.value)


def test_an_oversized_template_is_refused_before_any_call():
    with pytest.raises(ValueError):
        check_body_size('x' * (TEMPLATE_BODY_LIMIT + 1))
    check_body_size('x' * TEMPLATE_BODY_LIMIT)


def test_the_plan_lists_what_the_template_declares():
    plan = template_plan(FakeCloudFormation(), 'Resources: {}')
    assert plan['resources'] == {'AWS::IAM::Role': ['DeployRole']}
    assert plan['capabilities'] == ['CAPABILITY_NAMED_IAM']
    assert plan['parameters'] == ['DeployerUserName']


def test_an_empty_update_is_recognised_only_with_its_reason():
    assert no_changes({'Status': 'FAILED', 'Changes': [],
                       'StatusReason': "The submitted information didn't contain changes. Submit different information "
                                       "to create a change set."})
    assert not no_changes({'Status': 'FAILED', 'Changes': [], 'StatusReason': 'Template format error'})
    assert not no_changes({'Status': 'CREATE_COMPLETE', 'Changes': []})


def test_change_lines_name_action_resource_and_replacement():
    lines = change_lines({'Changes': [
        {'ResourceChange': {'Action': 'Add', 'LogicalResourceId': 'DeployRole', 'ResourceType': 'AWS::IAM::Role'}},
        {'ResourceChange': {'Action': 'Modify', 'LogicalResourceId': 'TemplateBucket',
                            'ResourceType': 'AWS::S3::Bucket', 'Replacement': 'True'}}]})
    assert lines == ['Add DeployRole (AWS::IAM::Role)', 'Modify TemplateBucket (AWS::S3::Bucket) replacement=True']
