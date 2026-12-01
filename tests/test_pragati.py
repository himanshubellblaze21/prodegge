"""
Offline checks for the Pragati integration (lambda/pragati). No AWS or network calls.

    python tests/test_pragati.py
"""
import hashlib
import hmac
import importlib.util
import io
import json
import os
import sys
import time
import urllib.error

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
os.environ.update(AWS_REGION='ap-south-1', AWS_DEFAULT_REGION='ap-south-1', DYNAMODB_TABLE='tbl',
                  RECORDINGS_BUCKET='rec', TRANSCRIPTS_BUCKET='tx', REPORTS_BUCKET='rep',
                  API_KEY_SECRET_ID='key-secret', HMAC_SECRET_ID='hmac-secret',
                  CALLBACK_URL='https://pragati.example/webhooks', MOCK_CALLBACK_ENABLED='1')
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location('pragati', os.path.join(REPO, 'lambda', 'pragati', 'handler.py'))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
import scorecards  # noqa: E402

passed = failed = 0


def check(name, got, want):
    global passed, failed
    ok = got == want
    passed, failed = passed + ok, failed + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + ('' if ok else f"\n       got {got!r}\n       want {want!r}"))


# ── fakes ─────────────────────────────────────────────────────────────────────
class FakeSecrets:
    def get_secret_value(self, SecretId):
        return {'SecretString': json.dumps({'api_key': 'K-123', 'hmac_secret': 'S-456'})}


class FakeTable:
    def __init__(self):
        self.items = {}

    def query(self, **kw):
        eid = kw['ExpressionAttributeValues'][':e']
        return {'Items': [dict(v) for k, v in self.items.items() if k[0] == eid]}

    def put_item(self, Item, **kw):
        self.items[(Item['evaluation_id'], Item['created_at'])] = dict(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames=None, **kw):
        it = self.items[(Key['evaluation_id'], Key['created_at'])]
        for k, v in (ExpressionAttributeNames or {}).items():
            it[v] = ExpressionAttributeValues[':v' + k[2:]]


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, FunctionName, InvocationType, Payload):
        self.calls.append((FunctionName, json.loads(Payload)))


class FakeS3:
    def __init__(self, objects=None):
        self.objects, self.puts = dict(objects or {}), []

    def get_object(self, Bucket, Key):
        return {'Body': io.BytesIO(json.dumps(self.objects[(Bucket, Key)]).encode())}

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append((Bucket, Key, len(Body)))


class Ctx:
    function_name = 'audio-pd-pragati-dev'


class FakeResponse(io.BytesIO):
    def __init__(self, body=b'', status=200, ctype='audio/mpeg'):
        super().__init__(body)
        self.status, self.headers = status, {'Content-Type': ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


p.secrets, p._secret_cache = FakeSecrets(), {}
GOOD = {'pragati_ref': '7f9c2b1e-1111-4a2b-9c3d-abcdef012345', 'recording_type': 'bcm_pd',
        'matrix_version': 'V2.2', 'audio_url': 'https://storage.prodigee.example/a.mp3?sig=x',
        'content_type': 'audio/mpeg', 'language': 'hi-IN'}


def api(route, body=None, key='K-123', job_id=None):
    ev = {'routeKey': route, 'headers': {'x-api-key': key} if key else {},
          'body': json.dumps(body) if body is not None else None,
          'requestContext': {'http': {'sourceIp': '203.0.113.9'}}}
    if job_id:
        ev['pathParameters'] = {'job_id': job_id}
    r = p.lambda_handler(ev, Ctx())
    return r['statusCode'], json.loads(r['body'])


print("\nsignature — X-Signature = hex HMAC-SHA256('<timestamp>.<raw body>')")
body, ts = b'{"a":1}', '1764400000'
want = hmac.new(b'S-456', b'1764400000.{"a":1}', hashlib.sha256).hexdigest()
check("sign matches Pragati's definition", p.sign(body, 'S-456', ts), want)
check("verify accepts a fresh, correct signature", p.verify(body, 'S-456', ts, want, now=1764400100), True)
check("verify rejects a changed body", p.verify(b'{"a":2}', 'S-456', ts, want, now=1764400100), False)
check("verify rejects a timestamp older than 5 minutes", p.verify(body, 'S-456', ts, want, now=1764400301), False)

print("\nrequest validation and mapping")
check("valid body", p.validate(dict(GOOD)), None)
check("bm_fi V2.2 is refused (BM is V2.1)", bool(p.validate({**GOOD, 'recording_type': 'bm_fi'})), True)
check("http link refused", bool(p.validate({**GOOD, 'audio_url': 'http://x/a.mp3'})), True)
check("bad pragati_ref refused", bool(p.validate({**GOOD, 'pragati_ref': 'a b'})), True)
check("matrix versions -> scorecards", [p.MATRIX_VERSIONS[k] for k in
      (('bcm_pd', 'V2.1'), ('bcm_pd', 'V2.2'), ('bm_fi', 'V2.1'), ('rcm_pd', 'V2.1'))], ['1', '2', '2', '2'])
check("every mapped scorecard exists", all(v in scorecards.registry()['versions'] for v in p.MATRIX_VERSIONS.values()), True)
check("job id is deterministic", p.job_id_for('abc') == p.job_id_for('abc') != p.job_id_for('abd'), True)

print("\nmasking — no customer name, PAN or mobile outside the transcript")
names = p.customer_names({'customer_name': 'सुनील राय'})
check("mobile, PAN, Aadhaar and name masked",
      p.mask('सुनील राय ने 98765 43210 दिया, PAN ABCDE1234F, आधार 1234 5678 9012; सुनील जी', names),
      '[customer] ने [mobile] दिया, PAN [pan], आधार [id]; [customer] जी')
check("rupee amounts are left alone", p.mask('₹8,00,000 और ₹15,000 EMI'), '₹8,00,000 और ₹15,000 EMI')
check("'Not stated' / 'Not given' are not names",
      p.customer_names({'customer_name': 'Not stated'}, {'customer_name': 'Not given'}), [])
# UAT 1 Dec 2026: the stored header said "Not given", the name heard was only in the
# raw outputs, and "जगदीश (Jagdish)" reached the evidence unmasked.
both = p.customer_names({'customer_name': 'Not given'}, {'customer_name': 'जगदीश (Jagdish)'})
check("name heard in the audio is masked in both spellings",
      p.mask('मेरा नाम जगदीश है — Jagdish ji, loan 7 lakh', both), 'मेरा नाम [customer] है — [customer] ji, loan 7 lakh')

# UAT 2 Dec 2026 (Postman run): names heard in Devanagari were written in
# English in notes ("Jagdish", "Sunil Ray"), and part of a mobile number.
for text, heard, want in (
        ('A1: customer Jagdish, village Bandriha Hut', 'जगदीश', 'A1: customer [customer], village Bandriha Hut'),
        ('Borrower identity established as Sunil Ray; only partial digits: 825307', 'सुनील राय',
         'Borrower identity established as [customer]; only partial digits: [mobile]'),
        ('Dharmendra confirmed the loan; Dharmender ji agreed', 'धर्मेंद्र', '[customer] confirmed the loan; [customer] ji agreed'),
        ('Jagdeesh said ₹7 lakh', 'जगदीश', '[customer] said ₹7 lakh'),
        ('Main business: kirana. Not said: Ram, stock.', 'राम', 'Main business: kirana. Not said: [customer], stock.'),
        ('BCM Satish Yadav visited; Mohan Lal is the neighbour', 'सुनील राय', 'BCM Satish Yadav visited; Mohan Lal is the neighbour'),
        ('डेट 2392026, loan ₹8,00,000, 800000 bricks, Ray of light', 'सुनील राय', 'डेट 2392026, loan ₹8,00,000, 800000 bricks, Ray of light')):
    check(f"cross-script mask: {text[:38]}…", p.mask(text, p.customer_names({'customer_name': heard})), want)

print("\nretry schedule — 1, 5, 15, 60 min, then hourly, for 24 h")
t0 = 1_000_000.0
check("delays after attempts 1-5", [p.next_retry(t0, n, t0) - t0 for n in range(1, 6)], [60, 300, 900, 3600, 3600])
check("stops after 24 h", p.next_retry(t0, 30, t0 + 23.5 * 3600), None)

print("\nPOST /v1/evaluations")
p.table, p.lam, p.s3 = FakeTable(), FakeLambda(), FakeS3()
check("no key -> 401", api('POST /v1/evaluations', GOOD, key=None)[0], 401)
check("wrong key -> 401", api('POST /v1/evaluations', GOOD, key='nope')[0], 401)
check("bad body -> 400", api('POST /v1/evaluations', {**GOOD, 'recording_type': 'xx'})[0], 400)
code, r = api('POST /v1/evaluations', GOOD)
job = r['job_id']
check("accepted -> 202 with job_id", (code, r['status'], job == p.job_id_for(GOOD['pragati_ref'])), (202, 'accepted', True))
item = next(iter(p.table.items.values()))
check("job stored with call type, scorecard and no audio link",
      (item['call_type'], item['scorecard_version'], 'audio_url' in item, item['source']),
      ('BCM_PHYSICAL_PD', '2', False, 'pragati'))
check("no placeholder customer_name stored (the evaluation must record the heard name)",
      'customer_name' in item, False)
check("download handed to an async ingest call",
      [(f, c['action'], c['audio_url'] == GOOD['audio_url']) for f, c in p.lam.calls],
      [('audio-pd-pragati-dev', 'ingest', True)])
code, r = api('POST /v1/evaluations', GOOD)
check("same pragati_ref again -> 200, same job, nothing new", (code, r['job_id'], r.get('duplicate'), len(p.lam.calls)),
      (200, job, True, 1))
check("GET while processing", api('GET /v1/evaluations/{job_id}', job_id=job)[1]['status'], 'processing')
check("GET unknown job -> 404", api('GET /v1/evaluations/{job_id}', job_id='eval-000000000000')[0], 404)

print("\none endpoint per recording type — /v1/bcm-pd, /v1/bm-fi, /v1/rcm-pd")
for path, rtype, version, call_type in (('bcm-pd', 'bcm_pd', 'V2.2', 'BCM_PHYSICAL_PD'),
                                        ('bm-fi', 'bm_fi', 'V2.1', 'BM_AUDIO_FI'),
                                        ('rcm-pd', 'rcm_pd', 'V2.1', 'RCM_AUDIO_PD')):
    body = {k: v for k, v in GOOD.items() if k != 'recording_type'}
    body.update(pragati_ref=f'typed-{path}', matrix_version=version)
    code, r = api(f'POST /v1/{path}/evaluations', body)
    stored = next(v for k, v in p.table.items.items() if k[0] == r.get('job_id'))
    check(f"POST /v1/{path}/evaluations without recording_type -> 202, {call_type}",
          (code, stored['recording_type'], stored['call_type']), (202, rtype, call_type))
    check(f"GET /v1/{path}/evaluations/{{job_id}} finds its own job",
          api(f'GET /v1/{path}/evaluations/{{job_id}}', job_id=r['job_id'])[1].get('status'), 'processing')
    other = 'bm-fi' if path != 'bm-fi' else 'rcm-pd'
    check(f"its job is not visible on /v1/{other}", api(f'GET /v1/{other}/evaluations/{{job_id}}', job_id=r['job_id'])[0], 404)
code, r = api('POST /v1/bcm-pd/evaluations', {**GOOD, 'pragati_ref': 'typed-mismatch', 'recording_type': 'bm_fi'})
check("bm_fi sent to the BCM endpoint -> 400", (code, 'this endpoint is for bcm_pd' in r['error']), (400, True))
check("matching recording_type on a typed endpoint is fine",
      api('POST /v1/bcm-pd/evaluations', {**GOOD, 'pragati_ref': 'typed-match'})[0], 202)
check("BM endpoint refuses a BCM-only matrix (V2.2)",
      api('POST /v1/bm-fi/evaluations', {k: v for k, v in GOOD.items() if k != 'recording_type'} | {'pragati_ref': 'x2'})[0], 400)
check("typed endpoints need the key too", api('POST /v1/rcm-pd/evaluations', GOOD, key=None)[0], 401)
p.lam.calls = p.lam.calls[:1]

print("\ningest — download, store, start the pipeline")
ingest_call = p.lam.calls[0][1]
p.urllib.request.urlopen = lambda req, timeout=0: FakeResponse(b'ID3' + b'\0' * 4000)
p.ingest(ingest_call)
check("mp3 stored under recordings/pragati/", p.s3.puts[0][:2], ('rec', f'recordings/pragati/{job}.mp3'))
check("mp3 goes straight to transcription with the scorecard",
      [(f, c['scorecard_version'], c['call_type']) for f, c in p.lam.calls[1:]],
      [('audio-pd-transcription-dev', '2', 'BCM_PHYSICAL_PD')])
item = next(iter(p.table.items.values()))
item['status'], p.lam.calls = 'RECEIVED', []
p.urllib.request.urlopen = lambda req, timeout=0: FakeResponse(b'\xff\xf1' + b'\0' * 4000, ctype='application/octet-stream')
p.ingest({**ingest_call, 'content_type': ''})
check("AAC (sniffed) goes to preprocessing", [f for f, c in p.lam.calls], ['audio-pd-preprocessing-dev'])
item['status'] = 'RECEIVED'
p.urllib.request.urlopen = lambda req, timeout=0: (_ for _ in ()).throw(urllib.error.HTTPError('u', 403, 'Expired', {}, None))
p.ingest(ingest_call)
item = next(iter(p.table.items.values()))
check("expired link -> job FAILED with the reason", (item['status'], 'download failed' in item['error_message'].lower()),
      ('FAILED', True))

print("\nresult in Pragati's format")
rubric = scorecards.config('BCM_PHYSICAL_PD', '2')
result = {'evaluator_model': 'global.anthropic.claude-haiku-4-5-20251001-v1:0', 'duration_seconds': 1012,
          'header': {'customer_name': 'Not given'},
          'items': [{'id': 'D5', 'score': 'Half', 'pts_scored': 2.0,
                     'evidence': 'सुनील राय बोले 15,000 भर देंगे, मोबाइल 9876543210',
                     'note': 'Not said: EMI of the loan asked.'}],
          'scoring': {'total_score': 62.0, 'total_applicable': 100, 'grade': 'NOT ACCEPTED', 'must_failures': [{'id': 'D5'}]},
          'red_flags': [{'code': 'PD-RF-4', 'title': 'Hand loan not in CRIF'}], 'segment_roles': ['Officer', 'Customer']}
transcript = {'segments': [{'start': 0, 'end': 4, 'speaker': 'Speaker 1', 'text': 'नमस्ते'},
                           {'start': 65, 'end': 70, 'speaker': 'Speaker 2', 'text': 'जी सुनील राय'}]}
p.s3 = FakeS3({('rep', 'evaluations/x/evaluation-result.json'): result, ('tx', 'transcripts/x/transcript.json'): transcript,
               ('rep', f"evaluations/{item['evaluation_id']}/raw-model-outputs.json"): {'header': {'customer_name': 'सुनील राय'}}})
done = {**item, 'status': 'COMPLETED', 'result_s3_key': 'evaluations/x/evaluation-result.json',
        'transcript_s3_key': 'transcripts/x/transcript.json', 'call_type': 'BCM_PHYSICAL_PD', 'scorecard_version': '2'}
out = p.build_result(done)
d5 = next(i for i in out['items'] if i['code'] == 'D5')
check("all 36 BCM V2.2 items, with label / max / must", (len(out['items']), d5['max'], d5['must'], d5['label'][:15]),
      (36, 4, True, 'COMFORTABLE EMI'))
check("item score and result", (d5['score'], d5['result']), (2.0, 'Half'))
check("evidence masked", d5['evidence'], '[customer] बोले 15,000 भर देंगे, मोबाइल [mobile]')
check("total, verdict, must_failed", (out['total'], out['verdict'], out['must_failed']),
      ({'score': 62.0, 'max': 100}, 'fail', ['D5']))
check("transcript with roles and times (names kept — the only field allowed)",
      out['transcript'], '[00:00] Officer: नमस्ते\n[01:05] Customer: जी सुनील राय')
check("top-level fields Pragati asked for", sorted(k for k in out if k in (
      'pragati_ref', 'job_id', 'status', 'recording_type', 'matrix_version', 'model', 'transcribe_engine',
      'duration_sec', 'transcript', 'items', 'total', 'verdict', 'error'))[:13],
      sorted(['pragati_ref', 'job_id', 'status', 'recording_type', 'matrix_version', 'model', 'transcribe_engine',
              'duration_sec', 'transcript', 'items', 'total', 'verdict', 'error']))
p.s3.objects[('rep', 'evaluations/y/evaluation-result.json')] = {
    'not_evaluable': True, 'duration_seconds': 735,
    'verdict': 'NOT EVALUABLE — a BCM Physical PD submission must be a self-audio recording …'}
ne = p.build_result({**done, 'result_s3_key': 'evaluations/y/evaluation-result.json', 'grade_band': 'NOT EVALUABLE'})
check("not evaluable -> done / fail with the reason, no zero scorecard",
      (ne['status'], ne['verdict'], ne['not_evaluable'], ne['items'], ne['total'], ne['reason'][:14]),
      ('done', 'fail', True, [], None, 'NOT EVALUABLE '))
failed_out = p.build_result({**item, 'status': 'FAILED', 'error_message': 'Audio download failed: expired'})
check("failed job -> status failed with error", (failed_out['status'], failed_out['items'], bool(failed_out['error'])),
      ('failed', [], True))

print("\ncallback — signed POST, Pragati's response codes")
sent = []


def fake_post(code):
    def go(req, timeout=0):
        sent.append(req)
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, 'x', {}, None)
        return FakeResponse(b'{}', status=code)
    return go


for code, want_state in ((200, 'DELIVERED'), (401, 'REJECTED'), (404, 'REJECTED'), (503, 'RETRY')):
    p.table = FakeTable()
    p.table.put_item(Item=dict(done))
    it = next(iter(p.table.items.values()))
    p.urllib.request.urlopen = fake_post(code)
    p.send_callback(it, 1_764_400_000.0)
    check(f"{code} -> {want_state}", it['callback_status'], want_state)
req = sent[0]
hdr = {k.lower(): v for k, v in req.header_items()}
check("callback signature verifies with the shared secret",
      p.verify(req.data, 'S-456', hdr['x-signature-timestamp'], hdr['x-signature'], now=1_764_400_000), True)
check("503 schedules a retry in 1 minute", float(it['callback_next_at']) - 1_764_400_000.0, 60.0)

print("\nmock callback (UAT stand-in for Pragati's webhook)")
ts = str(int(time.time()))
ok_ev = {'routeKey': 'POST /v1/mock-callback', 'body': '{"pragati_ref":"r1"}',
         'headers': {'X-Signature-Timestamp': ts, 'X-Signature': p.sign(b'{"pragati_ref":"r1"}', 'S-456', ts)}}
check("good signature -> 200", p.lambda_handler(ok_ev, Ctx())['statusCode'], 200)
bad_ev = {**ok_ev, 'headers': {**ok_ev['headers'], 'X-Signature': '00'}}
check("bad signature -> 401", p.lambda_handler(bad_ev, Ctx())['statusCode'], 401)

print("\ntick — callbacks due, audio deletion, stuck jobs, 7-day purge")
from datetime import datetime, timedelta  # noqa: E402


class TickTable(FakeTable):
    def scan(self, **kw):
        return {'Items': [dict(v) for v in self.items.values() if v.get('source') == 'pragati']}

    def delete_item(self, Key):
        self.items.pop((Key['evaluation_id'], Key['created_at']), None)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames=None, **kw):
        if 'callback_lease' in UpdateExpression:     # claim(): always granted here
            return
        super().update_item(Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames)


class TickS3(FakeS3):
    def __init__(self, objects):
        super().__init__(objects)
        self.deleted = []

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)

    def delete_objects(self, Bucket, Delete):
        self.deleted += [o['Key'] for o in Delete['Objects']]

    def get_paginator(self, name):
        objs = self.objects

        class P:
            def paginate(self, Bucket, Prefix):
                return [{'Contents': [{'Key': k} for (b, k) in objs if b == Bucket and k.startswith(Prefix)]}]
        return P()


def iso(days=0, minutes=0):
    return (datetime.utcnow() - timedelta(days=days, minutes=minutes)).isoformat()


base = {'source': 'pragati', 'pragati_ref': 'r', 'recording_type': 'bcm_pd', 'matrix_version': 'V2.2',
        'call_type': 'BCM_PHYSICAL_PD', 'scorecard_version': '2', 'callback_status': 'PENDING'}
p.table = TickTable()
jobs = {
    'old':   {**base, 'evaluation_id': 'eval-000000000001', 'created_at': iso(days=8), 'status': 'COMPLETED',
              'recording_s3_key': 'recordings/pragati/eval-000000000001.mp3'},
    'stuck': {**base, 'evaluation_id': 'eval-000000000002', 'created_at': iso(minutes=150), 'status': 'EVALUATING'},
    'busy':  {**base, 'evaluation_id': 'eval-000000000003', 'created_at': iso(minutes=5), 'status': 'TRANSCRIBING'},
    'done':  {**done, **base, 'evaluation_id': 'eval-000000000004', 'created_at': iso(minutes=9),
              'recording_s3_key': 'recordings/pragati/eval-000000000004.mp3'},
    'later': {**done, **base, 'evaluation_id': 'eval-000000000005', 'created_at': iso(minutes=9),
              'callback_status': 'RETRY', 'callback_next_at': time.time() + 600, 'audio_deleted_at': 'x'},
}
for j in jobs.values():
    p.table.put_item(Item=dict(j))
p.s3 = TickS3({**p.s3.objects,
               ('rep', 'evaluations/eval-000000000001/evaluation-result.json'): {},
               ('tx', 'transcripts/eval-000000000001/transcript.json'): {}})
sent.clear()
p.urllib.request.urlopen = fake_post(200)
p.tick()
state = {n: p.table.items.get((j['evaluation_id'], j['created_at'])) for n, j in jobs.items()}
check("8-day-old job purged: record and files", (state['old'], sorted(k for k in p.s3.deleted if '000000000001' in k)),
      (None, ['evaluations/eval-000000000001/evaluation-result.json', 'recordings/pragati/eval-000000000001.mp3',
              'transcripts/eval-000000000001/transcript.json']))
check("job running over 2 h -> FAILED, reported", (state['stuck']['status'], state['stuck']['callback_status']),
      ('FAILED', 'DELIVERED'))
check("job still running is left alone", (state['busy']['status'], state['busy']['callback_status'], state['busy'].get('audio_deleted_at')),
      ('TRANSCRIBING', 'PENDING', None))
check("finished job: audio deleted and callback delivered",
      ('recordings/pragati/eval-000000000004.mp3' in p.s3.deleted, state['done']['callback_status']), (True, 'DELIVERED'))
check("retry not yet due is not sent", state['later']['callback_status'], 'RETRY')
check("exactly two callbacks sent (stuck + done)", len(sent), 2)
p.CALLBACK_URL, sent[:] = '', []
p.table.put_item(Item={**jobs['done'], 'evaluation_id': 'eval-000000000006', 'callback_status': 'PENDING'})
p.tick()
check("no webhook configured -> nothing sent (results via GET only)", len(sent), 0)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
