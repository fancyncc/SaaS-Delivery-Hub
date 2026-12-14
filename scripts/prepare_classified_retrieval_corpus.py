"""Extend frozen 192-case fixtures without changing their source bytes or labels.

New labels are explicitly agent drafts. No model runs or review approvals are
invented; use the normal paired recorder/calibration/review flow after generation.
"""

import argparse
import hashlib
import json
import shutil
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'backend/evaluations/retrieval'


def prepare(output):
    output = Path(output).resolve()
    if output == BASE.resolve() or output.exists():
        raise ValueError('Use a new output directory to preserve frozen evaluation inputs')
    cases = [json.loads(line) for line in (BASE / 'cases.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    fixtures = output / 'fixtures'
    fixtures.mkdir(parents=True)
    for document in {c['document'] for c in cases}:
        shutil.copyfile(BASE / document, output / document)
    domains = list(dict.fromkeys(c['domain'] for c in cases if c['format'] == 'md'))
    for domain in domains:
        original = (BASE / 'fixtures' / f'{domain}.md').read_text(encoding='utf-8')
        blocks = original.split('\n\n')
        heading = blocks[0].lstrip('# ')
        record = dict(block.split(': ', 1) for block in blocks[1:] if ': ' in block)
        for fmt in ('html', 'py', 'ts', 'log', 'jsonl'):
            encoded = json.dumps(record, ensure_ascii=False)
            text = {
                'html': '<h1>' + escape(heading) + '</h1>' + ''.join('<p>' + escape(k + ': ' + v) + '</p>' for k, v in record.items()),
                'py': '# ' + heading + '\npolicy = ' + repr(record) + '\n',
                'ts': '// ' + heading + '\nexport const policy = ' + encoded + ' as const;\n',
                'log': f"2026-12-05T10:00:00Z INFO service={domain} trace={record['id']}\n" + '\n'.join(k + ': ' + v for k, v in record.items()) + '\n',
                'jsonl': json.dumps({'timestamp': '2026-12-05T10:00:00Z', 'service': domain,
                                    'trace_id': record['id'], **record}, ensure_ascii=False) + '\n',
            }[fmt]
            (fixtures / f'{domain}.{fmt}').write_text(text, encoding='utf-8')
            cases.extend({**c, 'id': c['id'].replace('-md-', f'-{fmt}-'), 'format': fmt,
                'document': f'fixtures/{domain}.{fmt}', 'provenance': 'synthetic_classified_fixture',
                'review_status': 'pending_independent_review'}
                for c in list(cases) if c['format'] == 'md' and c['domain'] == domain)
    (output / 'cases.jsonl').write_text(''.join(json.dumps(c, ensure_ascii=False) + '\n' for c in cases), encoding='utf-8')
    sources = [{'document': name, 'sha256': hashlib.sha256((output / name).read_bytes()).hexdigest(),
                'source_kind': 'synthetic_fixture', 'license': 'repository license'} for name in sorted({c['document'] for c in cases})]
    (output / 'sources.json').write_text(json.dumps({'independent_review_completed': False,
        'customer_documents': False, 'sources': sources}, ensure_ascii=False, indent=2), encoding='utf-8')
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cases = prepare(args.output)
    print(f'{len(cases)} draft questions; {len({c["format"] for c in cases})} formats; independent review pending')


if __name__ == '__main__':
    main()
