"""
Local Haiku test harness — scores recordings with Claude Haiku (Bedrock in a
second AWS account) using the *unchanged* production evaluation and Excel
code, without touching the deployed Nova Pro stack.

    python local-haiku/server.py check              # verify both accounts + Haiku access
    python local-haiku/server.py                    # API on http://localhost:8787
    python local-haiku/server.py rescore eval-...   # re-score stored recordings from the CLI

How it stays isolated:
  * Upload, transcription and transcripts are the deployed pipeline (account A).
    A new upload is therefore also scored by Nova Pro in the cloud, as usual.
  * The evaluation and Excel Lambda handlers are imported and run here, with
    their Bedrock client swapped for Haiku (account B), and their DynamoDB /
    S3 writes redirected to local-haiku/data/. Nothing is written to account A
    by this process except what the normal upload flow writes.
  * Deleting the local-haiku/ folder removes the whole Haiku version.
"""
import importlib.util
import io
import json
import os
import re
import sys
import threading
import time
import traceback
import types
from datetime import datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DATA_DIR = os.environ.get('HAIKU_DATA_DIR') or os.path.join(HERE, 'data')

# ── Configuration (env vars) ──────────────────────────────────────────────────
REGION         = 'ap-south-1'                                  # where the app lives
APP_PROFILE    = os.environ.get('APP_AWS_PROFILE')             # None = default credentials
HAIKU_PROFILE  = os.environ.get('HAIKU_AWS_PROFILE', 'dev')
HAIKU_REGION   = os.environ.get('HAIKU_REGION', 'ap-south-1')
HAIKU_MODEL_ID = os.environ.get('HAIKU_MODEL_ID', 'global.anthropic.claude-haiku-4-5-20251001-v1:0')
PORT           = int(os.environ.get('HAIKU_PORT', '8787'))
MAX_PARALLEL   = int(os.environ.get('HAIKU_MAX_PARALLEL', '2'))
TRANSCRIPT_WAIT_SECS = int(os.environ.get('HAIKU_TRANSCRIPT_WAIT', '1800'))
# Extra instructions sent to Haiku as the system prompt on every call, to fix
# what the client found in its scorecards. Set to "none" to run without them
# (PowerShell cannot set an empty env var: $env:X='' deletes it).
# The production rulebook (lambda/evaluation/evaluator_rules.md) is always
# sent; this optional extra file is for trying out further instructions.
INSTRUCTIONS_FILE = os.environ.get('HAIKU_INSTRUCTIONS', '')
if INSTRUCTIONS_FILE.strip().lower() in ('', 'none', 'off'):
    INSTRUCTIONS_FILE = ''

# The deployed Lambdas' environment (audio-pd-*-dev).
for k, v in {
    'AWS_REGION': REGION, 'AWS_DEFAULT_REGION': REGION,
    'TRANSCRIPTS_BUCKET': 'audio-pd-transcripts-dev',
    'REPORTS_BUCKET': 'audio-pd-reports-dev',
    'RECORDINGS_BUCKET': 'audio-pd-recordings-dev',
    'TEMPLATE_BUCKET': 'audio-pd-reports-dev',
    'DYNAMODB_TABLE': 'audio-pd-evaluations-dev',
    'EVALUATION_LAMBDA_NAME': 'audio-pd-evaluation-dev',
    'TRANSCRIPTION_LAMBDA_ARN': 'arn:aws:lambda:ap-south-1:172873869063:function:audio-pd-transcription-dev',
}.items():
    os.environ.setdefault(k, v)
if APP_PROFILE:
    os.environ['AWS_PROFILE'] = APP_PROFILE

import socket  # noqa: E402
import boto3  # noqa: E402  (after AWS_PROFILE/region are set)
from botocore.config import Config  # noqa: E402
from botocore.exceptions import ConnectionError as BotoConnectionError, HTTPClientError  # noqa: E402

# How long a job waits for the internet to come back before giving up.
NETWORK_WAIT_SECS = int(os.environ.get('HAIKU_NETWORK_WAIT', '900'))
NET_ERRORS = (BotoConnectionError, HTTPClientError)
SSO_EXPIRED_MSG = f'Haiku login expired — run: aws sso login --profile {HAIKU_PROFILE}, then re-score'


def network_up():
    for host in (f'bedrock-runtime.{HAIKU_REGION}.amazonaws.com', f's3.{REGION}.amazonaws.com'):
        try:
            socket.getaddrinfo(host, 443)
        except OSError:
            return False
    return True


def with_network_retry(fn, what):
    """Run an AWS call; if the network is down, wait for it to come back and
    retry, instead of letting the pipeline fail or silently skip a pass."""
    deadline = time.time() + NETWORK_WAIT_SECS
    while True:
        try:
            return fn()
        except NET_ERRORS as e:
            if time.time() >= deadline:
                _job.net_failed = True
                raise
            print(f'[net] {what}: {str(e)[:120]} — waiting for the connection to come back')
            time.sleep(10)
            while not network_up() and time.time() < deadline:
                time.sleep(10)

sys.path.insert(0, REPO)  # scorecards/


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


api = _load('prod_api_handler', os.path.join(REPO, 'lambda', 'api', 'handler.py'))
ev  = _load('prod_evaluation_handler', os.path.join(REPO, 'lambda', 'evaluation', 'handler.py'))
xl  = _load('prod_excel_handler', os.path.join(REPO, 'lambda', 'excel-generator', 'handler.py'))
_pdf_render = None

EVAL_ID_RE = re.compile(r'^eval-[0-9a-f]{6,32}$')
CALL_TYPE_LABELS = {'BCM_PHYSICAL_PD': 'BCM_PD', 'BM_AUDIO_FI': 'BM_FI', 'RCM_AUDIO_PD': 'RCM_PD'}


def _json_default(o):
    if isinstance(o, Decimal):
        return float(o)
    return str(o)


# ── Local store: one folder per evaluation under local-haiku/data/ ────────────
class Store:
    def __init__(self, root):
        self.root = root
        self.lock = threading.RLock()
        os.makedirs(root, exist_ok=True)

    def path(self, eid, name=''):
        if not EVAL_ID_RE.match(eid or ''):
            raise ValueError(f'bad evaluation id: {eid!r}')
        return os.path.join(self.root, eid, name)

    def get(self, eid):
        p = self.path(eid, 'record.json')
        with self.lock:
            if not os.path.exists(p):
                return None
            with open(p, encoding='utf-8') as f:
                return json.load(f)

    def put(self, eid, rec):
        with self.lock:
            os.makedirs(self.path(eid), exist_ok=True)
            tmp = self.path(eid, 'record.json.tmp')
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(rec, f, indent=2, ensure_ascii=False, default=_json_default)
            os.replace(tmp, self.path(eid, 'record.json'))

    def update(self, eid, **fields):
        with self.lock:
            rec = self.get(eid) or {'evaluation_id': eid}
            rec.update(fields)
            self.put(eid, rec)
            return rec

    def all(self):
        out = []
        for name in os.listdir(self.root):
            if EVAL_ID_RE.match(name):
                rec = self.get(name)
                if rec:
                    out.append(rec)
        return out


store = Store(DATA_DIR)


# ── Stand-ins injected into the production handlers ───────────────────────────
class LocalTable:
    """DynamoDB Table stand-in: the handlers' update_item calls land in the
    local record instead of the shared audio-pd-evaluations table. Reads of
    the upload record (officer, call date, PRAGATI data) go to the real
    table — read only."""

    def __init__(self, real=None):
        self._real = real

    def get_item(self, **kw):
        return with_network_retry(lambda: self._real.get_item(**kw), 'dynamodb read') if self._real else {}

    def query(self, **kw):
        return with_network_retry(lambda: self._real.query(**kw), 'dynamodb read') if self._real \
            else {'Items': []}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None,
                    ExpressionAttributeNames=None, **_):
        names, values = ExpressionAttributeNames or {}, ExpressionAttributeValues or {}
        m = re.match(r'\s*SET\s+(.*?)(?:\s+REMOVE\s+(.*))?\s*$', UpdateExpression, re.S)
        if not m:
            raise ValueError(f'unsupported UpdateExpression: {UpdateExpression}')
        with store.lock:
            rec = store.get(Key['evaluation_id']) or dict(Key)
            for part in m.group(1).split(','):
                k, v = (s.strip() for s in part.split('=', 1))
                rec[names.get(k, k)] = values[v]
            for k in (m.group(2) or '').split(','):
                k = k.strip()
                if k:
                    rec.pop(names.get(k, k), None)
            store.put(Key['evaluation_id'], rec)
        return {}


class LocalDynamo:
    def __init__(self, real=None):
        self._real = real

    def Table(self, name):
        return LocalTable(self._real.Table(name) if self._real else None)


class SandboxS3:
    """Reads fall through to the real buckets (transcripts, templates); writes
    go to local-haiku/data/. Any other write call is refused outright."""
    READS = {'get_object', 'head_object', 'list_objects_v2', 'generate_presigned_url'}

    def __init__(self, real):
        self._real = real

    @staticmethod
    def local_path(bucket, key):
        m = re.match(r'^evaluations/(eval-[0-9a-f]+)/([^/]+)$', key)
        if m:
            return store.path(m.group(1), m.group(2))
        return os.path.join(DATA_DIR, '_s3', bucket, *key.split('/'))

    def put_object(self, Bucket, Key, Body, **_):
        p = self.local_path(Bucket, Key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(Body.encode('utf-8') if isinstance(Body, str) else Body)
        return {}

    def get_object(self, Bucket, Key, **kw):
        p = self.local_path(Bucket, Key)
        if os.path.exists(p):
            with open(p, 'rb') as f:
                return {'Body': io.BytesIO(f.read())}

        def fetch():
            # Read the body inside the retry, so a drop mid-download retries too.
            r = self._real.get_object(Bucket=Bucket, Key=Key, **kw)
            return {**r, 'Body': io.BytesIO(r['Body'].read())}
        return with_network_retry(fetch, f's3 get {Key}')

    def __getattr__(self, name):
        if name in self.READS:
            method = getattr(self._real, name)
            return lambda *a, **k: with_network_retry(lambda: method(*a, **k), f's3 {name}')
        raise PermissionError(f'S3 {name} is blocked in the Haiku sandbox')


_job = threading.local()


def load_instructions():
    """Read on every call, so edits to the file apply to the next call."""
    if not INSTRUCTIONS_FILE:
        return ''
    with open(INSTRUCTIONS_FILE, encoding='utf-8') as f:
        return f.read().strip()


def instructions_tag():
    import hashlib
    text = load_instructions()
    return hashlib.sha1(text.encode('utf-8')).hexdigest()[:10] if text else 'none'


class HaikuRuntime:
    """bedrock-runtime stand-in: sends the evaluation handler's Converse
    requests to Haiku in the other account (SSO profile), with network-drop
    handling and token accounting."""

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    @property
    def client(self):
        with self._lock:
            if self._client is None:
                self._client = boto3.Session(profile_name=HAIKU_PROFILE, region_name=HAIKU_REGION).client(
                    'bedrock-runtime',
                    config=Config(read_timeout=300, connect_timeout=60,
                                  retries={'max_attempts': 10, 'mode': 'adaptive'}))
            return self._client

    def converse(self, **request):
        # Haiku 4.5 rejects temperature and top_p together.
        cfg = {k: v for k, v in (request.get('inferenceConfig') or {}).items() if k != 'topP'}
        kwargs = {'modelId': HAIKU_MODEL_ID, 'messages': request['messages'], 'inferenceConfig': cfg}
        system = list(request.get('system') or [])
        extra = load_instructions()
        if extra:
            system.append({'text': extra})
        if system:
            kwargs['system'] = system
        try:
            r = with_network_retry(lambda: self.client.converse(**kwargs), 'haiku call')
        except Exception as e:
            # An expired SSO login fails every call; record it so the job
            # reports it plainly instead of scoring with every pass failed.
            if re.search(r'expired|ExpiredToken|UnauthorizedSSOToken|SSOTokenLoad|refresh failed', str(e), re.I) \
                    or type(e).__name__ in ('UnauthorizedSSOTokenError', 'SSOTokenLoadError', 'TokenRetrievalError'):
                _job.fatal = SSO_EXPIRED_MSG
            raise
        usage = r.get('usage', {})
        eid = getattr(_job, 'eid', None)
        if eid:
            with store.lock:
                rec = store.get(eid) or {}
                u = rec.get('haiku_usage') or {'calls': 0, 'input_tokens': 0, 'output_tokens': 0}
                u['calls'] += 1
                u['input_tokens'] += usage.get('inputTokens', 0)
                u['output_tokens'] += usage.get('outputTokens', 0)
                rec['haiku_usage'] = u
                store.put(eid, rec)
        return r


class LocalExcelLambda:
    """The evaluation handler fires the Excel Lambda when it finishes; run the
    Excel handler here instead, against the local result."""

    def invoke(self, Payload, **_):
        xl.lambda_handler(json.loads(Payload), None)
        return {'StatusCode': 202}


ev.bedrock_runtime = HaikuRuntime()
ev.BEDROCK_ROLE_ARN = ''              # the SSO profile reaches the Haiku account directly
ev.BEDROCK_MODEL_ID = HAIKU_MODEL_ID
# The 1.5s production pause is for the Nova account's small quota; Haiku's
# throttling is handled by the client's adaptive retries.
ev.INTER_CALL_DELAY = float(os.environ.get('HAIKU_INTER_CALL_DELAY', '0.5'))
ev.dynamodb = LocalDynamo(ev.dynamodb)
ev.s3_client = SandboxS3(ev.s3_client)
ev.boto3 = types.SimpleNamespace(
    client=lambda svc, *a, **k: LocalExcelLambda() if svc == 'lambda' else boto3.client(svc, *a, **k),
    resource=boto3.resource)
# Testing only: score BCM interviews that production refuses as NOT EVALUABLE
# (not a self-audio report), to compare evaluators on those recordings.
if os.environ.get('HAIKU_SKIP_SELF_AUDIO_GATE') == '1':
    ev.check_bcm_self_audio = lambda transcript, segments: {
        'is_self_audio': True, 'confidence': 'skipped', 'kind': 'gate_skipped',
        'reason': 'self-audio gate skipped (HAIKU_SKIP_SELF_AUDIO_GATE=1)'}
xl.dynamodb = LocalDynamo(xl.dynamodb)
xl.s3_client = SandboxS3(xl.s3_client)


# ── Haiku jobs ────────────────────────────────────────────────────────────────
_slots = threading.Semaphore(MAX_PARALLEL)
_running = set()
_running_lock = threading.Lock()
_real_table = api.dynamodb.Table(os.environ['DYNAMODB_TABLE'])


def real_item(eid):
    items = with_network_retry(lambda: _real_table.query(
        KeyConditionExpression='evaluation_id = :e', ExpressionAttributeValues={':e': eid},
        ScanIndexForward=False, Limit=1)['Items'], 'dynamodb status')
    return items[0] if items else None


def register(eid, **seed):
    """Create the local record for an evaluation (keeps an existing one)."""
    with store.lock:
        rec = store.get(eid) or {'evaluation_id': eid}
        for k, v in seed.items():
            if v is not None and k not in rec:
                rec[k] = v
        store.put(eid, rec)


def start_job(eid, requested_call_type=None):
    with _running_lock:
        if eid in _running:
            return False
        _running.add(eid)
    threading.Thread(target=_run_job, args=(eid, requested_call_type), daemon=True,
                     name=f'haiku-{eid}').start()
    return True


def _run_job(eid, requested_call_type=None):
    try:
        run_haiku(eid, requested_call_type)
    except Exception as e:
        traceback.print_exc()
        store.update(eid, status='FAILED', error_message=f'Haiku run failed: {e}')
    finally:
        with _running_lock:
            _running.discard(eid)


def wait_for_transcript(eid):
    """Wait for the deployed pipeline to transcribe the recording, mirroring
    its progress into the local record so the UI's tracker moves."""
    deadline = time.time() + TRANSCRIPT_WAIT_SECS
    while time.time() < deadline:
        item = real_item(eid)
        if item is None:
            raise LookupError(f'{eid} not found in {os.environ["DYNAMODB_TABLE"]}')
        if item.get('transcript_s3_key'):
            return item
        status = item.get('status', '')
        if status in ('TRANSCRIPTION_FAILED', 'FAILED'):
            raise RuntimeError(item.get('error_message') or f'pipeline status {status}')
        store.update(eid, status=status or 'PREPROCESSING')
        time.sleep(10)
    raise TimeoutError('transcript not ready after waiting')


def run_haiku(eid, requested_call_type=None):
    item = wait_for_transcript(eid)
    rec = store.get(eid) or {}
    call_type = requested_call_type or rec.get('requested_call_type') or item.get('call_type') or 'AUTO_DETECT'
    # Clear any previous Haiku result for this evaluation before re-scoring.
    store.put(eid, {
        'evaluation_id': eid,
        'created_at': item.get('created_at'),
        'application_id': item.get('application_id'),
        'customer_name': item.get('customer_name'),
        'filename': item.get('filename'),
        'language_code': item.get('language_code'),
        'requested_call_type': call_type,
        'call_type': call_type,
        'transcript_s3_key': item['transcript_s3_key'],
        'recording_s3_key': item.get('recording_s3_key'),
        'evaluator_model': HAIKU_MODEL_ID,
        'prompt_version': ev.PROMPT_VERSION,
        'haiku_instructions': instructions_tag(),
        'status': 'EVALUATING',
        'haiku_queued_at': datetime.utcnow().isoformat(),
    })
    tdata = json.loads(ev.s3_client.get_object(
        Bucket=os.environ['TRANSCRIPTS_BUCKET'], Key=item['transcript_s3_key'])['Body'].read())
    ends = [s.get('end', 0) or 0 for s in tdata.get('segments', [])]
    duration = int(float(max(ends))) + 1 if ends else None

    payload = {
        'evaluation_id': eid,
        'transcript_s3_key': item['transcript_s3_key'],
        'recording_s3_key': item.get('recording_s3_key'),
        'created_at': item.get('created_at'),
        'application_id': item.get('application_id') or 'UNKNOWN',
        'call_type': call_type,
        'language_code': item.get('language_code', 'hi-IN'),
        'audio_duration_seconds': duration,
    }
    with _slots:
        started = time.time()
        r = None
        for attempt in (1, 2):
            _job.eid, _job.net_failed, _job.fatal = eid, False, None
            try:
                print(f'[haiku] {eid}: scoring with {HAIKU_MODEL_ID} (attempt {attempt})')
                r = ev.lambda_handler(payload, None)
            finally:
                _job.eid = None
            if _job.fatal:
                store.update(eid, status='FAILED', error_message=_job.fatal, **NO_RESULT)
                return r
            if not _job.net_failed:
                break
            # A pass was skipped because the network stayed down: the score is
            # incomplete, so do not publish it.
            print(f'[haiku] {eid}: network failures during attempt {attempt}')
            if attempt == 2:
                store.update(eid, status='FAILED', error_message=(
                    'No internet connection to AWS during scoring — the result would be '
                    'incomplete, so it was not published. Re-score when the connection is back.'),
                    **NO_RESULT)
                return r
            store.update(eid, status='EVALUATING')
        retry_excel_if_failed(eid)
    store.update(eid, haiku_seconds=round(time.time() - started, 1))
    print(f'[haiku] {eid}: done in {time.time() - started:.0f}s -> {(r or {}).get("body", "")[:200]}')
    return r


# Fields cleared when a run is rejected, so no partial score or scorecard is shown.
NO_RESULT = {'total_score': None, 'grade_band': None, 'verdict': None,
             'excel_s3_key': None, 'result_s3_key': None}


def retry_excel_if_failed(eid, attempts=3):
    """The scoring is done and saved; only the Excel step failed. Rebuild it."""
    for n in range(attempts):
        rec = store.get(eid) or {}
        if rec.get('status') != 'EXCEL_FAILED':
            return
        print(f'[haiku] {eid}: Excel failed ({rec.get("error_message", "")[:100]}) — retry {n + 1}')
        time.sleep(5 * (n + 1))
        xl.lambda_handler({'evaluation_id': eid, 'result_s3_key': rec['result_s3_key'],
                           'created_at': rec.get('created_at'), 'call_type': rec.get('call_type'),
                           'scorecard_version': rec.get('scorecard_version')}, None)
    rec = store.get(eid) or {}
    if rec.get('status') == 'EXCEL_FAILED':
        store.update(eid, status='FAILED')


# Statuses of a job that was cut off (server stopped, PC restarted) or that a
# network outage left incomplete. They are re-run when the server starts.
RESUMABLE = {'UPLOADED', 'PREPROCESSING', 'TRANSCRIBING', 'TRANSCRIBED', 'EVALUATING',
             'EXCEL_GENERATING', 'EXCEL_FAILED'}


def resume_unfinished():
    for rec in store.all():
        if rec.get('status') in RESUMABLE:
            print(f"[haiku] resuming {rec['evaluation_id']} (was {rec.get('status')})")
            start_job(rec['evaluation_id'], rec.get('requested_call_type'))


# ── HTTP API (same routes as the deployed API, served from the local store) ────
CORS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': 'Content-Type,X-Amz-Date,Authorization,X-Api-Key,X-Amz-Security-Token',
    'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS',
}


def _file_url(eid, name, filename):
    return f'http://localhost:{PORT}/files/{eid}/{name}?filename={quote(filename)}'


def _download_name(rec, ext):
    short = CALL_TYPE_LABELS.get(rec.get('call_type'), 'AUDIO_PD')
    version = rec.get('scorecard_version')
    ver = f'_v{version}' if version not in (None, '', '0') else ''
    app_id = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(rec.get('application_id') or rec['evaluation_id']))
    return f'{short}_Scorecard{ver}_{app_id}_HAIKU.{ext}'


def _render_pdf(eid, rec):
    global _pdf_render
    xlsx_path, pdf_path = store.path(eid, 'scorecard.xlsx'), store.path(eid, 'scorecard.pdf')
    if os.path.exists(pdf_path) and os.path.getmtime(pdf_path) >= os.path.getmtime(xlsx_path):
        return
    if _pdf_render is None:
        _pdf_render = _load('prod_pdf_render', os.path.join(REPO, 'lambda', 'pdf-export', 'pdf_render.py'))
    short_label = {'BCM_PHYSICAL_PD': 'BCM Physical PD', 'BM_AUDIO_FI': 'BM Audio FI',
                   'RCM_AUDIO_PD': 'RCM Audio PD'}.get(rec.get('call_type'), 'Audio PD')
    with open(xlsx_path, 'rb') as f:
        pdf = _pdf_render.workbook_to_pdf(
            f.read(), doc_title=f"{short_label} Scorecard (Haiku) — {rec.get('application_id') or eid}")
    with open(pdf_path, 'wb') as f:
        f.write(pdf)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if '/status' not in self.path:  # the UI polls status every few seconds
            sys.stderr.write(f'[http] {self.command} {self.path} -> {args[1] if len(args) > 1 else ""}\n')

    def _send(self, status, body, headers=None, raw=False):
        data = body if raw else json.dumps(body, default=_json_default).encode('utf-8')
        self.send_response(status)
        for k, v in {**CORS, **({} if raw else {'Content-Type': 'application/json'}), **(headers or {})}.items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _relay(self, lambda_response):
        self._send(lambda_response['statusCode'], json.loads(lambda_response.get('body') or '{}'))

    def _api_event(self, path, body=None, eid=None):
        return {'httpMethod': self.command, 'path': path, 'body': body or '{}',
                'pathParameters': {'evaluation_id': eid} if eid else None,
                'queryStringParameters': None}

    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        try:
            self._get()
        except Exception as e:
            traceback.print_exc()
            self._send(500, {'error': str(e)})

    def do_POST(self):
        try:
            self._post()
        except Exception as e:
            traceback.print_exc()
            self._send(500, {'error': str(e)})

    def _get(self):
        url = urlparse(self.path)
        path, query = url.path.rstrip('/'), parse_qs(url.query)

        if path == '/haiku/info':
            return self._send(200, {'model': HAIKU_MODEL_ID, 'haiku_profile': HAIKU_PROFILE,
                                    'haiku_region': HAIKU_REGION, 'running': sorted(_running)})

        m = re.match(r'^/files/(eval-[0-9a-f]+)/(scorecard\.xlsx|scorecard\.pdf)$', path)
        if m:
            p = store.path(m.group(1), m.group(2))
            if not os.path.exists(p):
                return self._send(404, {'error': 'file not found'})
            with open(p, 'rb') as f:
                data = f.read()
            ctype = ('application/pdf' if p.endswith('.pdf') else
                     'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            name = re.sub(r'[^A-Za-z0-9_.-]+', '_', query.get('filename', [m.group(2)])[0])
            return self._send(200, data, raw=True, headers={
                'Content-Type': ctype, 'Content-Disposition': f'attachment; filename="{name}"'})

        if path == '/evaluations':
            items = store.all()
            st, ct = query.get('status', [None])[0], query.get('call_type', [None])[0]
            items = [i for i in items if (not st or i.get('status') == st)
                     and (not ct or i.get('call_type') == ct)]
            items.sort(key=lambda i: i.get('created_at') or '', reverse=True)
            return self._send(200, {'evaluations': items[:100], 'count': len(items[:100])})

        m = re.match(r'^/evaluations/(eval-[0-9a-f]+)(?:/(status|transcript|excel|pdf))?$', path)
        if not m:
            return self._send(404, {'error': 'Endpoint not found'})
        eid, sub = m.group(1), m.group(2)

        if sub == 'transcript':   # transcripts are shared with the deployed pipeline
            r = api.lambda_handler(self._api_event(path, eid=eid), None)
            data = json.loads(r.get('body') or '{}')
            local = store.path(eid, 'evaluation-result.json')
            if r['statusCode'] == 200 and os.path.exists(local):
                with open(local, encoding='utf-8') as f:
                    # Roles from THIS (Haiku) evaluation, not the deployed one.
                    data['speakers'] = {k: v for k, v in (data.get('speakers') or {}).items()}
                    for seg in data.get('segments') or []:
                        seg.pop('role', None)
                    api.apply_speaker_roles(data, json.load(f))
            return self._send(r['statusCode'], data)

        rec = store.get(eid)
        if rec is None:
            return self._send(404, {'error': 'Not a Haiku evaluation — re-score it first '
                                             '(python local-haiku/server.py rescore ' + eid + ')'})
        if sub == 'status':
            return self._send(200, rec)
        if sub == 'excel':
            if not rec.get('excel_s3_key') or not os.path.exists(store.path(eid, 'scorecard.xlsx')):
                return self._send(404, {'error': 'Excel scorecard not available yet'})
            name = _download_name(rec, 'xlsx')
            return self._send(200, {'download_url': _file_url(eid, 'scorecard.xlsx', name),
                                    'filename': name, 'excel_s3_key': rec['excel_s3_key'],
                                    'call_type': rec.get('call_type')})
        if sub == 'pdf':
            if not rec.get('excel_s3_key') or not os.path.exists(store.path(eid, 'scorecard.xlsx')):
                return self._send(404, {'error': 'Scorecard not available yet'})
            try:
                _render_pdf(eid, rec)
            except Exception as e:   # e.g. uharfbuzz missing, or its DLL blocked on this PC
                print(f'[pdf] render failed: {e}')
                return self._send(501, {'error': 'PDF export is not available in the local Haiku '
                                                 'version — please download the Excel scorecard.'})
            name = _download_name(rec, 'pdf')
            return self._send(200, {'download_url': _file_url(eid, 'scorecard.pdf', name), 'filename': name})

        result_path = store.path(eid, 'evaluation-result.json')
        result_data = None
        if rec.get('result_s3_key') and os.path.exists(result_path):
            with open(result_path, encoding='utf-8') as f:
                result_data = json.load(f)
        return self._send(200, {**rec, 'result_data': result_data})

    def _post(self):
        path = urlparse(self.path).path.rstrip('/')
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length).decode('utf-8') if length else '{}'
        body = json.loads(raw or '{}')

        m = re.match(r'^/haiku/rescore/(eval-[0-9a-f]+)$', path)
        if m:
            eid = m.group(1)
            register(eid, status='EVALUATING')
            started = start_job(eid, body.get('call_type'))
            return self._send(202, {'evaluation_id': eid, 'started': started})

        if path == '/upload/presigned':
            r = api.lambda_handler(self._api_event(path, raw), None)
            data = json.loads(r.get('body') or '{}')
            eid = data.get('evaluation_id')
            if r['statusCode'] == 200 and eid:
                existing = store.get(eid)
                register(eid, application_id=body.get('application_id'),
                         customer_name=body.get('customer_name'), filename=body.get('filename'),
                         requested_call_type=body.get('call_type'),
                         created_at=datetime.utcnow().isoformat(),
                         status='PENDING_UPLOAD' if not data.get('cached') else 'EVALUATING')
                if data.get('cached'):
                    # Same file already processed by the deployed pipeline: reuse its
                    # transcript, score it with Haiku unless that was already done.
                    if not (existing and existing.get('status') == 'COMPLETED'):
                        start_job(eid, body.get('call_type'))
                    # Report the Haiku figures, never the Nova ones; the upload
                    # page polls /status, which follows the Haiku run.
                    rec = store.get(eid)
                    data.update({k: rec.get(k) for k in ('total_score', 'grade_band', 'verdict',
                                                         'completed_at', 'excel_s3_key')})
            return self._send(r['statusCode'], data)

        if path == '/upload/complete':
            r = api.lambda_handler(self._api_event(path, raw), None)
            eid = body.get('evaluation_id')
            if r['statusCode'] == 200 and eid:
                register(eid, status='TRANSCRIBING')
                start_job(eid)
            return self._relay(r)

        return self._send(404, {'error': 'Endpoint not found'})


# ── CLI ──────────────────────────────────────────────────────────────────────
def check():
    ok = True
    try:
        who = boto3.client('sts').get_caller_identity()
        print(f"App account  : {who['Account']} ({who['Arn']})")
    except Exception as e:
        ok = False
        print(f'App account  : FAILED — {e}')
    try:
        s = boto3.Session(profile_name=HAIKU_PROFILE, region_name=HAIKU_REGION)
        who = s.client('sts').get_caller_identity()
        print(f"Haiku account: {who['Account']} ({who['Arn']}) via profile '{HAIKU_PROFILE}'")
    except Exception as e:
        print(f"Haiku account: FAILED — {e}\n  -> run: aws sso login --profile {HAIKU_PROFILE}")
        return False
    try:
        r = ev.bedrock_runtime.client.converse(
            modelId=HAIKU_MODEL_ID, messages=[{'role': 'user', 'content': [{'text': 'Reply with OK'}]}],
            inferenceConfig={'maxTokens': 5})
        print(f"Haiku model  : {HAIKU_MODEL_ID} in {HAIKU_REGION} -> "
              f"{r['output']['message']['content'][0]['text']!r}")
    except Exception as e:
        ok = False
        print(f'Haiku model  : FAILED — {e}')
        try:
            profiles = s.client('bedrock').list_inference_profiles()['inferenceProfileSummaries']
            ids = [p['inferenceProfileId'] for p in profiles if 'haiku' in p['inferenceProfileId']]
            print('  Haiku inference profiles in this region:', ', '.join(ids) or 'none')
            print('  -> set HAIKU_MODEL_ID to one of these (and enable model access in the Bedrock console)')
        except Exception:
            pass
    return ok


def main():
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
    args = sys.argv[1:]
    if args[:1] == ['check']:
        sys.exit(0 if check() else 1)
    if args[:1] == ['rescore']:
        for eid in args[1:]:
            register(eid, status='EVALUATING')
            run_haiku(eid)
            rec = store.get(eid)
            print(f"==> {eid}: {rec.get('status')} | score {rec.get('total_score')} | "
                  f"{rec.get('grade_band')} | {rec.get('haiku_usage')}")
        return
    print(f'Haiku test API on http://localhost:{PORT}  (model {HAIKU_MODEL_ID}, '
          f'profile {HAIKU_PROFILE}, region {HAIKU_REGION})')
    print(f'Results are stored in {DATA_DIR}')
    resume_unfinished()
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
