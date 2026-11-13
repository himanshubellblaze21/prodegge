"""
Regression check against Prodigee's review of the Haiku evaluator
("Haiku Evaluator — Corrections Required", 09 Oct 2026, sections 8 and 9).

Scores the 7 reviewed recordings with Claude Haiku through the local harness
(local-haiku/server.py — real Bedrock calls, nothing written to AWS), then
compares with Prodigee's expected marks:

    python tests/haiku_regression.py                 # score all 7, then report
    python tests/haiku_regression.py --no-run        # report on results already scored
    python tests/haiku_regression.py PD-1 RCM-3      # only these recordings
    python tests/haiku_regression.py --out DIR       # where results go (default tests/output/regression)

Needs the Haiku account login:  aws sso login --profile dev
"""
import argparse
import io
import json
import os
import re
import sys
import threading
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RECORDINGS = {
    # ref: (evaluation id, call type, expected total in test mode, valid in live mode)
    'PD-1':  ('eval-eb0628599a2b', 'BCM_PHYSICAL_PD', 38,   False),   # 7.1 min
    'PD-2':  ('eval-b60a661a6c29', 'BCM_PHYSICAL_PD', 31.5, False),   # 5.6 min
    'FI-1':  ('eval-ea596ec2d277', 'BM_AUDIO_FI',     30.5, False),   # 4.0 min
    'FI-2':  ('eval-1bcaf8834e3c', 'BM_AUDIO_FI',     13,   False),   # 1.6 min
    'RCM-1': ('eval-7b68836e693b', 'RCM_AUDIO_PD',    40.5, True),    # 18.6 min
    'RCM-2': ('eval-be32f2e54539', 'RCM_AUDIO_PD',    41.5, False),   # 21.4 min
    'RCM-3': ('eval-2b127687ec58', 'RCM_AUDIO_PD',    44,   False),   # customer side inaudible
}

# Section 8: the 42 fixed test cases — (ref, item, Haiku's earlier mark, expected, why).
CASES = [
    ('PD-1', 'A1', 'Half', 'Yes', 'All 5 elements said — quote-check error (P5)'),
    ('PD-1', 'A5', 'No', 'Half', '"Photo also taken" said, no list (M7)'),
    ('PD-1', 'F3', 'Half', 'No', 'Five Star BT — originals / other mortgage not addressed (M6)'),
    ('PD-1', 'G3', 'Half', 'No', 'No warning sign named, "none" not said (M1)'),
    ('PD-2', 'A2', 'No', 'Half', 'Met during PD; date, time, companion missing (M7)'),
    ('PD-2', 'B9', 'Half', 'No', 'No BCM view on the business (M1)'),
    ('PD-2', 'C3', 'Half', 'Yes', 'Milk for home use only — no dairy income (M7)'),
    ('PD-2', 'C4', 'Half', 'No', '₹550 per student is the main business (M5)'),
    ('PD-2', 'D1', 'Yes', 'Half', "Yashoda's loans: no lender / amount / outstanding (M4)"),
    ('PD-2', 'D3', 'Half', 'No', 'No expense figure; ₹550 is income (M5)'),
    ('PD-2', 'F3', 'No', 'Half', 'IIFL mortgage disclosed; genuineness not said (M6)'),
    ('PD-2', 'G4', 'Yes', 'Half', '"What I could not verify" not said (M7)'),
    ('FI-1', 'E3', 'Yes', 'No', '"Applied anywhere else?" never asked (M5)'),
    ('FI-1', 'D3', 'Half', 'No', 'Additional incomes not asked (M5)'),
    ('FI-1', 'F1', 'Half', 'No', 'Collateral property never asked (M5)'),
    ('FI-1', 'G1', 'No', 'Half', 'Open questions; under 5 minutes (M6)'),
    ('FI-2', 'C2', 'Half', 'Yes', 'Customer said ₹8,00,000 — quote-check error (P5)'),
    ('FI-2', 'C3', 'Half', 'No', 'End use never asked — re-check paraphrase (P6)'),
    ('FI-2', 'D2', 'Half', 'No', 'Other businesses never asked — re-check paraphrase (P6)'),
    ('RCM-1', 'A3', 'Yes', 'Half', 'RCM named Prodigee himself; evidence was the loan-amount line (M7)'),
    ('RCM-1', 'B4', 'Half', 'No', "Mortgage line was another lender's process (M2)"),
    ('RCM-1', 'B6', 'Half', 'No', 'Fresh vs BT never asked (M2, M6)'),
    ('RCM-1', 'D6', 'Half', 'No', 'Centring rental is not a loan (P6)'),
    ('RCM-1', 'E3', 'Yes', 'Half', 'Status of other applications not established (M6)'),
    ('RCM-1', 'I2', 'Half', 'No', 'Never confirmed BLAP / no waiver (M2)'),
    ('RCM-2', 'B4', 'Half', 'No', "Mortgage never explained — Haiku's own note (M6)"),
    ('RCM-2', 'B5', 'No', 'Half', 'Register photo requested [07:18]'),
    ('RCM-2', 'D2', 'Half', 'Yes', 'Profit per house, rates, labour, brick profit, register asked'),
    ('RCM-2', 'E1', 'Half', 'Yes', 'Every bureau loan reconciled with the customer (M6)'),
    ('RCM-2', 'E2', 'Yes', 'Half', '"No bounce" read as "no group loan" (M9)'),
    ('RCM-2', 'F3', 'Half', 'No', 'Farm land used for the house (M5)'),
    ('RCM-2', 'G3', 'Half', 'Yes', 'Five Star loan "मकान पे" — mortgaged, lender named (M6)'),
    ('RCM-2', 'H1', 'Half', 'No', 'EMI capacity never asked (M6)'),
    ('RCM-3', 'A2', 'Half', 'Yes', 'Full name and own mobile number confirmed (M6)'),
    ('RCM-3', 'A3', 'No', 'Half', 'RCM named the branch himself — leading (M8)'),
    ('RCM-3', 'A4', 'Half', 'No', 'Wife mentioned only for her loans'),
    ('RCM-3', 'B1', 'Yes', 'Half', "Only the RCM's figure is in the transcript (M2)"),
    ('RCM-3', 'B6', 'Half', 'No', 'Fresh vs BT never asked (M6)'),
    ('RCM-3', 'C3', 'Half', 'No', 'No utilisation plan — re-check (P6)'),
    ('RCM-3', 'E1', 'Yes', 'Half', "Wife's and son's loans: no lender / EMI (M4)"),
    ('RCM-3', 'H2', 'Half', 'No', "Surplus never calculated — Haiku's own note (M6)"),
    ('RCM-3', 'I3', 'No', 'Half', '"सैंक्शन होगा तो आपको लेटर मिलेगा" [13:50]'),
]

# Section 6 R2: decisive red flags the recording must produce (ref, code, words to find).
EXPECTED_FLAGS = [
    ('RCM-3', 'RF-3', r'milch|cow|buffalo|गाय|भैंस|restricted'),
    ('RCM-3', 'RF-9', r'emi|income'),
    ('RCM-1', None,   r'co-?borrower|mother|bholi|समाधान|settle'),
]
NOT_EXPECTED_FLAGS = [   # R1: flags the recording does not support
    ('RCM-1', 'RF-3', r'centring|centering|plate'),
    ('PD-1', 'PD-RF-1', r'staged|fake'),
]

AUDIT_WORDS = re.compile(r're-?check|audit|element|cited words|capped|evaluator|found on re', re.I)


def score(refs, out_dir):
    os.environ['HAIKU_DATA_DIR'] = out_dir
    os.environ.setdefault('EVALUATION_MODE', 'test')
    sys.argv = [sys.argv[0]]
    sys.path.insert(0, os.path.join(REPO, 'local-haiku'))
    import server  # noqa: E402  (configured by the env above)
    if not server.check():
        sys.exit('Haiku is not reachable — run: aws sso login --profile dev')
    errors = {}

    def run(ref):
        eid = RECORDINGS[ref][0]
        try:
            server.register(eid, status='EVALUATING')
            server.run_haiku(eid)
        except Exception as e:  # noqa: BLE001 — reported per recording
            errors[ref] = str(e)
    threads = [threading.Thread(target=run, args=(r,)) for r in refs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def load(out_dir, eid):
    path = os.path.join(out_dir, eid, 'evaluation-result.json')
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def report(refs, out_dir):
    lines, summary = [], {'cases': 0, 'cases_match': 0}
    for ref in refs:
        eid, call_type, want_total, want_valid = RECORDINGS[ref]
        res = load(out_dir, eid)
        lines.append(f'\n=== {ref}  {eid}  {call_type}')
        if not res:
            lines.append('  NOT SCORED')
            continue
        items = {i['id']: i for i in res.get('items', [])}
        sc = res.get('scoring') or {}
        total = sc.get('total_score')
        validity = res.get('validity') or {}
        lines.append(f"  total {total} (expected {want_total}) | {sc.get('verdict', res.get('verdict', ''))}")
        lines.append(f"  validity {validity.get('checks')} -> valid={validity.get('valid')} "
                     f"(expected live: {want_valid}) {validity.get('reasons')}")
        aud = res.get('audibility') or {}
        lines.append(f"  audible {aud.get('both_sides_audible')} | unanswered "
                     f"{len(aud.get('unanswered', []))}/{aud.get('officer_questions_total')} | "
                     f"third voice {len(aud.get('third_voice', []))} lines")
        for r, cid, before, want, why in CASES:
            if r != ref:
                continue
            got = (items.get(cid) or {}).get('score', '—')
            ok = got == want
            summary['cases'] += 1
            summary['cases_match'] += ok
            lines.append(f"  {'OK  ' if ok else 'MISS'} {cid:3} got {got:4} want {want:4} (was {before:4}) "
                         f"— {why}")
            if not ok:
                lines.append(f"         note: {(items.get(cid) or {}).get('note', '')}")
        # Go-live criteria that can be measured on the result itself (section 9).
        notes = [i.get('note') or '' for i in items.values()]
        long_notes = sum(len(n.split()) > 25 for n in notes)
        audit_notes = sum(bool(AUDIT_WORDS.search(n)) for n in notes)
        credited = [i for i in items.values() if i.get('score') in ('Yes', 'Half')]
        unverified = [i['id'] for i in credited if i.get('evidence') and not i.get('evidence_verified')]
        signs = res.get('warning_signs') or []
        hdr = res.get('header') or {}
        lines.append(f"  notes >25 words: {long_notes} | notes with audit text: {audit_notes} | "
                     f"credited quotes not found: {len(unverified)} {unverified or ''}")
        lines.append(f"  warning signs marked: {len(signs)} "
                     f"({sum(s['status'] == 'flag' for s in signs)} flag, "
                     f"{sum(s['status'].startswith('cannot') for s in signs)} cannot check) | "
                     f"header: app={hdr.get('application_id')} officer={hdr.get('officer_name')} "
                     f"date={hdr.get('call_date')} same-day={hdr.get('same_day')}")
        flags = res.get('red_flags') or []
        lines.append('  red flags: ' + ('; '.join(f"{f['code']} {f['title']}" for f in flags) or 'none'))
        for r, code, pattern in EXPECTED_FLAGS:
            if r == ref:
                hit = any((code is None or f['code'] == code) and
                          re.search(pattern, f"{f['title']} {f['detail']} {f['evidence']}", re.I) for f in flags)
                lines.append(f"  {'OK  ' if hit else 'MISS'} expected flag {code or 'any'} /{pattern}/")
        for r, code, pattern in NOT_EXPECTED_FLAGS:
            if r == ref:
                hit = any(f['code'] == code and re.search(pattern, f"{f['title']} {f['detail']}", re.I)
                          for f in flags)
                lines.append(f"  {'MISS' if hit else 'OK  '} no {code} /{pattern}/ flag")
        conduct = (res.get('officer_conduct') or {}).get('instances', [])
        lines.append(f"  officer leading / feeding: {len(conduct)} instance(s) "
                     + '; '.join(f"[{c['timestamp']}] {c['type']}" for c in conduct[:8]))
    pct = 100 * summary['cases_match'] / summary['cases'] if summary['cases'] else 0
    lines.append(f"\nREGRESSION CASES: {summary['cases_match']} / {summary['cases']} match ({pct:.0f}%)")
    return '\n'.join(lines), summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('refs', nargs='*')
    ap.add_argument('--no-run', action='store_true')
    ap.add_argument('--out', default=os.path.join(REPO, 'tests', 'output', 'regression'))
    args = ap.parse_args()
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
    refs = args.refs or list(RECORDINGS)
    bad = [r for r in refs if r not in RECORDINGS]
    if bad:
        sys.exit(f'unknown recording(s): {bad} — choose from {list(RECORDINGS)}')
    os.makedirs(args.out, exist_ok=True)
    if not args.no_run:
        errors = score(refs, args.out)
        for ref, err in errors.items():
            print(f'{ref}: scoring failed — {err}')
    text, summary = report(refs, args.out)
    print(text)
    stamp = datetime.now().strftime('%Y%m%d-%H%M')
    with open(os.path.join(args.out, f'report-{stamp}.txt'), 'w', encoding='utf-8') as f:
        f.write(text)


if __name__ == '__main__':
    main()
