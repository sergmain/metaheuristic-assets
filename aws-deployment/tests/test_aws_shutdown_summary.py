import json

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
    assert text.splitlines()[-1] == 'outcome: not verified - the verify step left no report'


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
