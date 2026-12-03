"""Deterministic independent-review fixtures for Learning worker tests."""
import json


def approve(payload):
    return {
        'verdict': 'approve',
        'summary': 'Synthetic independent judge approved each scoped change.',
        'coverage': [{
            'change_id': change['change_id'],
            'verdict': 'approve',
            'source_anchor': change['source_anchor'],
            'candidate_anchor': change['candidate_anchor'],
            'rationale': 'The fixture change preserves requirements and improves the stated behavior.',
        } for change in payload['changes']],
    }


def approved_review_response(prompt, output_dir):
    """Write a structured approval covering every machine-computed hunk."""
    payload = json.loads(prompt.split('\n', 1)[1])
    result = approve(payload)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / 'response.txt').write_text(json.dumps(result), encoding='utf-8')
    return {'status': 'completed'}


def dispatch_learning_model(optimizer, prompt, output_dir, model, **kwargs):
    """Route structured judge calls to a local fixture; all other calls are optimizer calls."""
    if kwargs.get('mode') == 'judge' or kwargs.get('output_schema', {}).get('required') == ['verdict', 'coverage', 'summary']:
        return approved_review_response(prompt, output_dir)
    return optimizer(prompt, output_dir, model, **kwargs)
