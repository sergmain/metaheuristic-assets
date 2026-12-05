# mh.asset.aws-prepare-env - prepares an AWS account for the mhdg-rg-* stacks: deploys the IAM template it is given
# (doc-processing-angular assemble/cloud-formation/00-deploy-iam.yaml) as one stack, with an administrator credential.
#
# Bootstrap only: the identities that template creates are what every later deploy and shutdown runs as, so this
# Function cannot run as them. Its Vault entry (AWS_BOOTSTRAP_AUTH, descriptor fn-aws-prepare-env) is meant to be
# deleted once the account is prepared.
#
# Mode is the production input (DAHF): exactly true -> a change set is created, written to the report, executed, and
# the stack's outputs are reported; anything else -> synthetic: the caller, the stack's state and what the template
# declares are read, and nothing is created.
#
# Two entry points over one core (prepare):
#   as an MH Function   python aws_prepare_env.py <params file>       credential from the Vault over the secret channel
#   by hand             python aws_prepare_env.py --profile P --region R --template FILE [--execute]

import json
import sys
import time

from aws_credential import credential_session, refuse_root
from cfn_stack import (change_lines, change_set_type, create_change_set, execute_change_set, no_changes,
                       stack_outputs, stack_status, template_plan)
from mh_task import is_production, output_target, read_input, require_meta, write_text

FUNCTION_TYPE = 'mh.asset.aws-prepare-env'
CAPABILITIES = ['CAPABILITY_NAMED_IAM']
TAGS = [{'Key': 'Application', 'Value': 'MHDG-RG'}]
CHANGE_SET_WAIT = {'Delay': 5, 'MaxAttempts': 60}
# 27.5 minutes: under the .mhsc timeout of 1800 s, so a slow stack ends with this Function's own report rather than
# with the Processor destroying it.
STACK_WAIT = {'Delay': 10, 'MaxAttempts': 165}


# ---------------------------------------------------------------------------------------------------
# THE CORE

def prepare(session, stack_name, template_body, production, log, now=time.gmtime):
    """(report, exit code). Reads first; changes the account only when production."""
    identity = session.client('sts').get_caller_identity()
    refuse_root(identity['Arn'])
    cf = session.client('cloudformation')
    report = {'mode': 'production' if production else 'synthetic', 'account': identity['Account'],
              'caller': identity['Arn'], 'region': session.region_name, 'stack': stack_name}
    log('account ' + identity['Account'] + ', region ' + str(session.region_name) + ', as ' + identity['Arn']
        + ', mode ' + report['mode'])

    status = stack_status(cf, stack_name)
    report['statusBefore'] = status
    kind = change_set_type(stack_name, status)
    report['changeSetType'] = kind
    report['template'] = template_plan(cf, template_body)
    log('stack ' + stack_name + ': ' + (status or 'absent') + ' -> ' + kind + ' change set; the template declares '
        + json.dumps(report['template']['resources']) + ', needs ' + str(report['template']['capabilities']))

    if not production:
        if status is not None and status != 'REVIEW_IN_PROGRESS':
            report['outputs'] = stack_outputs(cf, stack_name)
        report['result'] = 'synthetic - nothing was created or changed'
        log(report['result'])
        return report, 0

    name = stack_name + '-' + time.strftime('%Y%m%d-%H%M%S', now())
    change_set = create_change_set(cf, stack_name, name, kind, template_body, CAPABILITIES, TAGS, CHANGE_SET_WAIT)
    report['changeSet'] = name
    if no_changes(change_set):
        cf.delete_change_set(StackName=stack_name, ChangeSetName=name)
        report['result'] = 'nothing to change'
        report['outputs'] = stack_outputs(cf, stack_name)
        log('nothing to change; the empty change set was deleted')
        return report, 0
    if change_set.get('Status') != 'CREATE_COMPLETE':
        report['result'] = 'change set ' + str(change_set.get('Status')) + ': ' + str(change_set.get('StatusReason'))
        log('FAILED: ' + report['result'])
        return report, 1

    report['changes'] = change_lines(change_set)
    for line in report['changes']:
        log('  ' + line)
    ok, after, failures = execute_change_set(cf, stack_name, name, kind, STACK_WAIT)
    report['statusAfter'] = after
    if not ok:
        report['failures'] = failures
        report['result'] = 'stack ' + stack_name + ' is ' + str(after) + ' - not completed'
        log('FAILED: ' + report['result'])
        for f in failures:
            log('  ' + str(f['logicalId']) + ' ' + str(f['status']) + ': ' + str(f['reason']))
        return report, 1

    report['outputs'] = stack_outputs(cf, stack_name)
    report['result'] = 'stack ' + stack_name + ' is ' + str(after)
    log(report['result'])
    for key, value in report['outputs'].items():
        log('  ' + key + ' = ' + value)
    return report, 0


# ---------------------------------------------------------------------------------------------------
# THE BOUNDARY

def run(task, credential):
    metas = task.get('metas') or []
    stack_name = require_meta(metas, 'stack-name')
    region = (read_input(task, 'region') or '').strip()
    template_body = read_input(task, 'template')
    production = is_production(read_input(task, 'production'))
    report_target = output_target(task, 'report')
    if not region:
        raise ValueError('the region input is empty')
    if not template_body or not template_body.strip():
        raise ValueError('the template input is empty')
    if credential is None:
        raise ValueError('no credential was handed over: the Function descriptor must declare the Vault entry as '
                         'api.keyCode, but the params file carries no secretPort / checkCode')

    session = credential_session(credential, region)
    report, code = prepare(session, stack_name, template_body, production, print)
    write_text(report_target, json.dumps(report, indent=2, ensure_ascii=False))
    return code


def manual(argv):
    import argparse
    import boto3

    parser = argparse.ArgumentParser(prog='aws_prepare_env.py')
    parser.add_argument('--profile', required=True)
    parser.add_argument('--region', required=True)
    parser.add_argument('--template', required=True, help='path to 00-deploy-iam.yaml')
    parser.add_argument('--stack-name', default='mh-deploy-iam')
    parser.add_argument('--execute', action='store_true', help='production: create and execute the change set')
    args = parser.parse_args(argv)
    with open(args.template, 'r', encoding='utf-8') as f:
        template_body = f.read()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    report, code = prepare(session, args.stack_name, template_body, args.execute, print)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return code


def main(argv):
    from botocore.exceptions import BotoCoreError, ClientError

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
