"""
Offline checks for the upload -> conversion -> transcription hand-off. No AWS calls.

Why this exists: every .aac upload (WhatsApp voice notes) failed with
"Unsupported audio format: aac". POST /upload/complete started transcription on
the raw file, and the preprocessing Lambda that should have converted it never
found the evaluation record (scan(Limit=5) reads only the first 5 items).

    python tests/test_audio_conversion.py
"""
import importlib.util
import json
import os
import sys

os.environ.update(AWS_REGION='ap-south-1', AWS_DEFAULT_REGION='ap-south-1',
                  RECORDINGS_BUCKET='rec', TRANSCRIPTS_BUCKET='tx', REPORTS_BUCKET='rep',
                  DYNAMODB_TABLE='tbl', TRANSCRIPTION_LAMBDA_ARN='transcription-fn')
REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
passed = failed = 0


def check(name, got, want):
    global passed, failed
    ok = got == want
    passed, failed = passed + ok, failed + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + ('' if ok else f"\n       got {got!r}, want {want!r}"))


def load(name):
    spec = importlib.util.spec_from_file_location(f'{name}_handler', os.path.join(REPO, 'lambda', name, 'handler.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, **kw):
        self.calls.append((kw['FunctionName'], json.loads(kw['Payload'])))
        return {'StatusCode': 202}


class FakeTable:
    def __init__(self, item=None):
        self.item, self.updates = item, []

    def query(self, **kw):
        return {'Items': [self.item] if self.item else []}

    def update_item(self, **kw):
        self.updates.append(kw['ExpressionAttributeValues'][next(iter(kw['ExpressionAttributeValues']))])


class FakeDynamo:
    def __init__(self, table):
        self.table = table

    def Table(self, name):
        return self.table


class FakeS3:
    def head_object(self, Bucket, Key):
        return {'ContentLength': 5 * 1024 * 1024}


def record(key):
    return {'evaluation_id': 'eval-x', 'created_at': '2026-11-30T00:00:00', 'recording_s3_key': key,
            'application_id': 'APP1', 'call_type': 'RCM_AUDIO_PD'}


print("\nPOST /upload/complete — which Lambda gets the recording")
api = load('api')
for key, fn, status in (('recordings/APP1/eval-x.aac', 'audio-pd-preprocessing-dev', 'PREPROCESSING'),
                        ('recordings/APP1/eval-x.OPUS', 'audio-pd-preprocessing-dev', 'PREPROCESSING'),
                        ('recordings/APP1/eval-x.mp3', 'transcription-fn', 'TRANSCRIBING'),
                        ('recordings/APP1/eval-x.m4a', 'transcription-fn', 'TRANSCRIBING')):
    lam, table = FakeLambda(), FakeTable(record(key))
    api.lambda_client, api.dynamodb = lam, FakeDynamo(table)
    r = api.trigger_transcription({'body': json.dumps({'evaluation_id': 'eval-x'})}, None)
    ext = key.rsplit('.', 1)[1]
    check(f".{ext}: invokes {fn}", [c[0] for c in lam.calls], [fn])
    check(f".{ext}: status {status}", (json.loads(r['body'])['status'], table.updates), (status, [status]))
check("API and preprocessing agree on formats needing conversion", api.NEEDS_CONVERSION,
      load('preprocessing').NEEDS_CONVERSION)

print("\npreprocessing — convert, then start transcription on the MP3")
pre = load('preprocessing')
pre.s3_client = FakeS3()
pre.convert_to_mp3 = lambda bucket, key: key.rsplit('.', 1)[0] + '_converted.mp3'

lam, table = FakeLambda(), FakeTable()
pre.lambda_client, pre.dynamodb = lam, FakeDynamo(table)
r = pre.lambda_handler({'Records': [{'s3': {'object': {'key': 'recordings/APP1/eval-x.aac'}}}]}, None)
check("S3 upload event: nothing invoked, record untouched", (lam.calls, table.updates), ([], []))

event = {k: v for k, v in record('recordings/APP1/eval-x.aac').items()}
r = pre.lambda_handler(event, None)
check("converts and returns 200", r['statusCode'], 200)
check("statuses written", table.updates, ['PREPROCESSING', 'VALIDATED'])
check("transcription started on the converted MP3",
      [(c[0], c[1]['recording_s3_key'], c[1]['call_type']) for c in lam.calls],
      [('audio-pd-transcription-dev', 'recordings/APP1/eval-x_converted.mp3', 'RCM_AUDIO_PD')])

lam, table = FakeLambda(), FakeTable()
pre.lambda_client, pre.dynamodb = lam, FakeDynamo(table)


def broken(bucket, key):
    raise Exception('ffmpeg failed: invalid data')


pre.convert_to_mp3 = broken
r = pre.lambda_handler(dict(event), None)
check("conversion failure: marked FAILED, no transcription", (r['statusCode'], table.updates[-1], lam.calls),
      (500, 'FAILED', []))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
