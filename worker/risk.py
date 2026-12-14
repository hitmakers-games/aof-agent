"""Require a risk assessment on every automatic PR result, including QA retries."""
import json
import re

from coding.publish import result, SECRET
from gateway.redaction import redact
from worker.run import TaskError

FIELDS = ('evidence', 'impact', 'proposal', 'tradeoff')


def extend(schema):
    schema['properties'].update(
        risk={'type':'string', 'enum':['ordinary','high','critical']},
        decision={'anyOf':[
            {'type':'null'},
            {'type':'object', 'properties':{name:{'type':'string'} for name in FIELDS},
             'required':list(FIELDS), 'additionalProperties':False}]})
    schema['required'].extend(['risk','decision'])


def parse(response, approved):
    try:
        data = json.loads(response)
    except ValueError:
        raise TaskError('Missing Jira report.') from None
    if not isinstance(data,dict) or 'decision' not in data or data.get('risk') not in ('ordinary','high','critical'):
        raise TaskError('Missing risk assessment. Publication stopped.')
    level, proposal = data.pop('risk'), data.pop('decision')
    report = json.dumps(data, ensure_ascii=False)
    result(report)
    if proposal is not None:
        if level!='critical' or not isinstance(proposal,dict) or set(proposal)!=set(FIELDS):
            raise TaskError('Invalid decision request. Publication stopped.')
        for name, value in proposal.items():
            value = ' '.join(value.split()) if isinstance(value,str) else ''
            if (not value or len(value)>180 or redact(value)!=value or SECRET.search(value.encode())
                    or re.search(r'://|www\.|@',value)):
                raise TaskError('The decision needs four short, non-sensitive statements.')
            proposal[name] = value
    elif level=='critical' and not approved:
        raise TaskError('Critical change lacks a scoped decision. Publication stopped.')
    elif approved and level!='critical' and data['outcome']=='completed':
        raise TaskError('Confirm the approved rule still applies and report critical risk, or request a new decision.')
    return report, proposal
