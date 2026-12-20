import json

from aws_shutdown import failure_report
from aws_shutdown_summary import run, summarize
from test_aws_shutdown import deployed_account, shut_down

NAMES = ['shutdownPlan', 'uiBucketReport', 'uiStackReport', 'serviceStackReport', 'dbProtectionReport',
         'databaseStackReport', 'networkStackReport', 'shutdownReport']


def reports_of_a_run(production):
    plan, reports, verify = shut_down(deployed_account(), production)
    return list(zip(NAMES, [plan] + [r for r, _ in reports] + [verify[0]]))


def test_the_summary_names_every_step_in_run_order_and_ends_with_the_outcome():
    text = summarize(reports_of_a_run(production=True))
    lines = text.splitlines()
    assert lines[0] == 'AWS shutdown - deployment dev, region us-west-1, mode production'
    order = [line.split(':')[0] for line in lines if line and not line.startswith(' ') and ':' in line][1:]
    assert order[:8] == ['plan', 'empty-ui-bucket', 'delete-stack mhdg-rg-dev-ui', 'delete-stack mhdg-rg-dev-service',
                         'db-protection-off mhdg-rg-dev-database', 'delete-stack mhdg-rg-dev-database',
                         'delete-stack mhdg-rg-dev-network', 'verify']
    assert '        leaves DbKey (AWS::KMS::Key, Retain)' in lines
    assert lines[-1].startswith('outcome: clean')


def test_a_missing_report_is_named_and_the_outcome_says_unverified():
    named = reports_of_a_run(production=False)[:3] + [('networkStackReport', None)]
    text = summarize(named)
    assert 'networkStackReport: no report' in text
    assert text.splitlines()[-1] == 'outcome: not verified - the last step left no report'


def test_run_reads_the_named_inputs_and_writes_the_text_output(tmp_path):
    inputs = []
    for i, (name, report) in enumerate(reports_of_a_run(production=False), start=1):
        path = tmp_path / 'variable' / str(i)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report), encoding='utf-8')
        inputs.append({'id': i, 'name': name, 'dataType': 'variable', 'empty': False})
    task = {'workingPath': str(tmp_path),
            'metas': [{'report-variables': ', '.join(NAMES)}, {'variable-for-summary': 'shutdownSummary'}],
            'inputs': inputs, 'outputs': [{'id': 200, 'name': 'shutdownSummary'}]}
    assert run(task) == 0
    text = (tmp_path / 'artifacts' / '200').read_text(encoding='utf-8')
    assert text.startswith('AWS shutdown - deployment dev, region us-west-1, mode synthetic')


# --- failed steps (on-failure = collect) and check = failed ----------------------------------------------------------

def with_a_failed_and_a_missing_step(named):
    named[3] = (named[3][0], dict(named[3][1], failed=True, result='FAILED: ClientError: denied'))
    named[5] = (named[5][0], None)
    return named


def test_failed_steps_and_missing_reports_are_named_at_the_top():
    lines = summarize(with_a_failed_and_a_missing_step(reports_of_a_run(production=False))).splitlines()
    assert lines[3] == 'FAILED 1 of 8 step(s): delete-stack mhdg-rg-dev-service'
    assert lines[4] == 'NO REPORT: databaseStackReport'
    assert 'delete-stack mhdg-rg-dev-service: FAILED: ClientError: denied' in lines


# every step of aws-shutdown-zero-spend-1.1 as (report variable, step, stack meta)
ZERO_SPEND_STEPS = [('shutdownPlan', 'plan', None), ('uiBucketReport', 'empty-ui-bucket', None),
                    ('singleStackReport', 'delete-stack', 'single'), ('uiStackReport', 'delete-stack', 'ui'),
                    ('serviceStackReport', 'delete-stack', 'service'), ('dbProtectionReport', 'db-protection-off', None),
                    ('databaseStackReport', 'delete-stack', 'database'), ('networkStackReport', 'delete-stack', 'network'),
                    ('storageStackReport', 'delete-stack', 'storage'), ('purgeReport', 'purge-leftovers', None),
                    ('sweepReport', 'billing-sweep', None), ('shutdownReport', 'verify', None)]


def test_failure_reports_of_every_step_are_summarized_not_crashed():
    # EC #16388 (2026-12-20): every step failed its AssumeRole; billing-sweep's failure report carries the deployment's
    # name in 'deployment', where its own report carries a list - the summary iterated the name and crashed
    named = []
    for name, step, stack in ZERO_SPEND_STEPS:
        report = failure_report(step, {'deployment': 'dev', 'stack': stack}, 'us-west-1', False,
                                RuntimeError('AccessDenied on AssumeRole'))
        named.append((name, dict(report, failed=True)))
    lines = summarize(named, 'AWS shutdown - zero spend').splitlines()
    assert lines[0] == 'AWS shutdown - zero spend - deployment dev, region us-west-1, mode synthetic'
    assert lines[3].startswith('FAILED 12 of 12 step(s): plan, empty-ui-bucket, delete-stack mhdg-rg-dev-single, ')
    assert 'billing-sweep: FAILED: RuntimeError: AccessDenied on AssumeRole' in lines
    assert 'verify: FAILED: RuntimeError: AccessDenied on AssumeRole' in lines


def _check_task(tmp_path, named):
    inputs = []
    for i, (name, report) in enumerate(named, start=1):
        if report is not None:
            path = tmp_path / 'variable' / str(i)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report), encoding='utf-8')
        inputs.append({'id': i, 'name': name, 'dataType': 'variable', 'empty': report is None})
    return {'workingPath': str(tmp_path),
            'metas': [{'report-variables': ', '.join(NAMES)}, {'check': 'failed'},
                      {'variable-for-outcome': 'shutdownOutcome'}],
            'inputs': inputs, 'outputs': [{'id': 300, 'name': 'shutdownOutcome'}]}


def test_check_failed_passes_a_run_where_every_step_reported_success(tmp_path):
    assert run(_check_task(tmp_path, reports_of_a_run(production=True))) == 0
    outcome = (tmp_path / 'artifacts' / '300').read_text(encoding='utf-8')
    assert outcome.startswith('OK - every one of the 8 step(s) left a report and none failed')


def test_check_failed_fails_the_run_when_a_step_failed_or_left_no_report(tmp_path, capsys):
    task = _check_task(tmp_path, with_a_failed_and_a_missing_step(reports_of_a_run(production=True)))
    assert run(task) == 1
    out = capsys.readouterr().out
    assert 'FAILED 1 of 8 step(s): delete-stack mhdg-rg-dev-service' in out
    assert 'NO REPORT: databaseStackReport' in out
    assert not (tmp_path / 'artifacts' / '300').exists()
