# mh.asset.aws-shutdown-summary - the termination node of aws-shutdown: reads the JSON report of every step, in run
# order, and writes one plain-text summary for a person. No AWS call and no Vault key: everything it says was already
# established by the steps.
#
# The report variables are named by meta 'report-variables' (comma-separated, in run order); the text goes to the
# output bound by meta 'variable-for-summary'.

import json
import os
import sys

from mh_task import meta_list, meta_value, output_target, read_variable, write_text

FUNCTION_TYPE = 'mh.asset.aws-shutdown-summary'


def _title(name, report):
    title = report.get('step') or name
    if report.get('stack') and report.get('step') != 'plan':
        title += ' ' + report['stack']
    return title


def _details(report):
    lines = []
    step = report.get('step')
    if step == 'plan':
        for s in report.get('stacks', []):
            lines.append('    ' + s['name'] + ': ' + str(s['status']) + ' -> ' + s['action'])
            for k in s.get('kept', []):
                lines.append('        leaves ' + k['logicalId'] + ' (' + k['type'] + ', ' + k['policy'] + ')'
                             + (', Object Lock ' + str(k['objectLock']) + ', ' + str(k.get('objectVersions')) + ' version(s)'
                                if 'objectLock' in k else ''))
        if report.get('uiBucket'):
            lines.append('    ui bucket ' + report['uiBucket']['bucket'] + ': '
                         + str(report['uiBucket']['objectVersions']) + ' object version(s)')
        if report.get('deletionProtection') is not None:
            lines.append('    database DeletionProtection: ' + report['deletionProtection'])
    for line in report.get('changes') or []:
        lines.append('    ' + line)
    for key, value in (report.get('outputs') or {}).items():
        lines.append('    ' + key + ' = ' + str(value))
    for f in report.get('failures') or []:
        lines.append('    FAILED ' + str(f.get('logicalId')) + ' ' + str(f.get('status')) + ': ' + str(f.get('reason')))
    if step == 'purge-leftovers':
        for i in report.get('items', []):
            lines.append('    ' + str(i.get('stack')) + '/' + str(i.get('logicalId')) + ' (' + str(i.get('type')) + ' '
                         + str(i.get('physicalId')) + '): ' + str(i.get('result')))
    if step == 'billing-sweep':
        for b in report.get('deployment', []):
            lines.append('    OF THE DEPLOYMENT, still billable: ' + b['type'] + ' ' + str(b['id']))
        for b in report.get('other', []):
            lines.append('    still charging, not the deployment\'s: ' + b['type'] + ' ' + str(b['id'])
                         + (' (' + str(b['name']) + ')' if b.get('name') else ''))
        for u in report.get('unreadable', []):
            lines.append('    not readable: ' + u['what'] + ' (' + u['error'] + ')')
        for d in report.get('cost') or []:
            lines.append('    cost ' + d['date'] + ': ' + str(d['amount']) + ' ' + d['unit'])
    if step == 'verify':
        for x in report.get('unresolved', []):
            lines.append('    STILL THERE ' + x)
        for x in report.get('billable', []):
            lines.append('    STILL BILLABLE ' + x)
        for s in report.get('stacks', []):
            for k in s.get('leftovers', []):
                lines.append('    left behind ' + s['name'] + '/' + k['logicalId'] + ' (' + k['type'] + '): ' + k['state'])
            for x in s.get('unexpectedSkips', []):
                lines.append('    UNEXPECTED DELETE_SKIPPED ' + s['name'] + '/' + x)
        tagged = report.get('tagged') or {}
        lines.append('    tagged resources: ' + str(len(tagged.get('kept', []))) + ' kept (storage), '
                     + str(len(tagged.get('expected', []))) + ' expected leftover(s), '
                     + str(len(tagged.get('unexpected', []))) + ' unexpected')
        for u in tagged.get('unexpected', []):
            lines.append('    UNEXPECTED ' + u['arn'] + ' (stack ' + str(u.get('stack')) + ', ' + str(u.get('logicalId'))
                         + ') - the tagging index can lag a deletion by minutes')
    return lines


def summarize(named_reports, title='AWS shutdown'):
    """[(variable name, parsed report or None)] in run order -> the summary text."""
    first = next((r for _, r in named_reports if r), None)
    if first is None:
        return title + ' - no step left a report\n'
    lines = [title + ' - deployment ' + str(first.get('deployment')) + ', region ' + str(first.get('region'))
             + ', mode ' + str(first.get('mode')),
             'as ' + str(first.get('caller')), '']
    for name, report in named_reports:
        if report is None:
            lines.append(name + ': no report')
            continue
        lines.append(_title(name, report) + ': ' + str(report.get('result')))
        lines.extend(_details(report))
    last = named_reports[-1][1]
    lines += ['', 'outcome: ' + (str(last.get('result')) if last and last.get('step') in ('verify', 'http-check', 'iam-check')
                                 else 'not verified - the last step left no report')]
    return '\n'.join(lines) + '\n'


def run(task):
    metas = task.get('metas') or []
    names = meta_list(metas, 'report-variables')
    target = output_target(task, 'summary')
    named = []
    for name in names:
        text = read_variable(task, name)
        named.append((name, json.loads(text) if text and text.strip() else None))
    summary = summarize(named, meta_value(metas, 'title') or 'AWS shutdown')
    write_text(target, summary)
    print(summary)
    return 0


def main(argv):
    import yaml

    print(FUNCTION_TYPE)
    print('Cwd: ', os.getcwd())
    print('Script: ', os.path.abspath(__file__))
    # the LAST positional argument is always the absolute path to the params file
    with open(argv[len(argv) - 1], 'r', encoding='utf-8') as stream:
        params = yaml.load(stream, Loader=yaml.FullLoader)
    try:
        return run(params['task'])
    except (ValueError, OSError) as e:
        print('FAILED: ' + type(e).__name__ + ': ' + str(e))
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
