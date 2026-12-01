"""
Pragati integration Lambda — Prodigee's PRAGATI system calls us, we call it back.
No front end: system to system.

  POST /v1/evaluations            Pragati asks us to score a recording (audio_url,
                                  a 15-minute download link). 202 + job_id.
  GET  /v1/evaluations/{job_id}   The result in the callback format — Pragati's
                                  fallback when a callback did not arrive.
  POST /v1/mock-callback          UAT only: a stand-in for Pragati's webhook that
                                  checks the signature exactly as Pragati will.
  {"action": "ingest"}            (async, from POST) download the audio into our
                                  bucket and start the existing pipeline.
  {"action": "tick"}              (EventBridge, every minute) send finished
                                  results to Pragati, retry failed callbacks,
                                  delete audio once processed, purge after 7 days.

Both directions are authenticated: Pragati sends x-api-key; our callbacks carry
X-Signature-Timestamp and X-Signature = hex HMAC-SHA256("<timestamp>.<raw body>").
Pragati sends no customer name, PAN or mobile, and the result carries none
outside the transcript (numbers in quotes and notes are masked).
"""
import hashlib, hmac, json, os, re, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr

import scorecards

REGION             = os.environ.get('AWS_REGION', 'ap-south-1')
DYNAMODB_TABLE     = os.environ['DYNAMODB_TABLE']
RECORDINGS_BUCKET  = os.environ['RECORDINGS_BUCKET']
TRANSCRIPTS_BUCKET = os.environ['TRANSCRIPTS_BUCKET']
REPORTS_BUCKET     = os.environ['REPORTS_BUCKET']
API_KEY_SECRET_ID  = os.environ.get('API_KEY_SECRET_ID', '')
HMAC_SECRET_ID     = os.environ.get('HMAC_SECRET_ID', '')
CALLBACK_URL       = os.environ.get('CALLBACK_URL', '')
MOCK_CALLBACK      = os.environ.get('MOCK_CALLBACK_ENABLED') == '1'
ALLOWED_SOURCE_IPS = {ip.strip() for ip in os.environ.get('ALLOWED_SOURCE_IPS', '').split(',') if ip.strip()}
ALLOWED_AUDIO_HOSTS = [h.strip().lower() for h in os.environ.get('ALLOWED_AUDIO_HOSTS', '').split(',') if h.strip()]
TRANSCRIPTION_LAMBDA = os.environ.get('TRANSCRIPTION_LAMBDA_NAME', 'audio-pd-transcription-dev')
PREPROCESSING_LAMBDA = os.environ.get('PREPROCESSING_LAMBDA_NAME', 'audio-pd-preprocessing-dev')
RETENTION_DAYS     = int(os.environ.get('RETENTION_DAYS', '7'))
MAX_AUDIO_BYTES    = int(os.environ.get('MAX_AUDIO_MB', '50')) * 1024 * 1024
STUCK_AFTER_SECS   = int(os.environ.get('STUCK_AFTER_MINUTES', '120')) * 60
SIGNATURE_MAX_AGE  = 300

dynamodb = boto3.resource('dynamodb', region_name=REGION)
table    = dynamodb.Table(DYNAMODB_TABLE)
s3       = boto3.client('s3', region_name=REGION)
lam      = boto3.client('lambda', region_name=REGION)
secrets  = boto3.client('secretsmanager', region_name=REGION)

# Pragati's recording_type -> our call type, and its matrix_version -> our
# scorecard version (scorecards/registry.json). BM and RCM are V2.1 in both
# v1 and v2; v2 carries the checklist scoring guidance, so V2.1 maps to v2.
CALL_TYPES = {'bcm_pd': 'BCM_PHYSICAL_PD', 'bm_fi': 'BM_AUDIO_FI', 'rcm_pd': 'RCM_AUDIO_PD'}
# One endpoint per recording type (/v1/bcm-pd/…, /v1/bm-fi/…, /v1/rcm-pd/…): the
# path fixes the type and its matrix. /v1/evaluations (type in the body) stays.
PATH_TYPES = {'bcm-pd': 'bcm_pd', 'bm-fi': 'bm_fi', 'rcm-pd': 'rcm_pd'}
MATRIX_VERSIONS = {
    ('bcm_pd', 'V2.1'): '1', ('bcm_pd', 'V2.2'): '2',
    ('bm_fi', 'V2.1'): '2', ('rcm_pd', 'V2.1'): '2',
}
# Formats Transcribe rejects go through the preprocessing Lambda (ffmpeg).
NEEDS_CONVERSION = {'aac', 'opus', 'wma', '3gp', 'caf'}
CONTENT_TYPES = {
    'audio/mpeg': 'mp3', 'audio/mp3': 'mp3', 'audio/mp4': 'm4a', 'audio/m4a': 'm4a', 'audio/x-m4a': 'm4a',
    'audio/aac': 'aac', 'audio/x-aac': 'aac', 'audio/aacp': 'aac', 'audio/wav': 'wav', 'audio/x-wav': 'wav',
    'audio/wave': 'wav', 'audio/ogg': 'ogg', 'audio/opus': 'opus', 'audio/webm': 'webm', 'audio/flac': 'flac',
    'audio/x-flac': 'flac', 'audio/amr': 'amr', 'audio/3gpp': '3gp', 'video/mp4': 'mp4',
}
DONE_STATES   = ('COMPLETED', 'EXCEL_GENERATING')
FAILED_STATES = ('FAILED', 'TRANSCRIPTION_FAILED')
# Pragati's retry schedule for 5xx / timeout: 1, 5, 15, 60 minutes, then hourly for 24 h.
RETRY_DELAYS = [60, 300, 900, 3600]
RETRY_WINDOW = 24 * 3600

_secret_cache = {}


def secret(secret_id: str, field: str) -> str:
    hit = _secret_cache.get(secret_id)
    if not hit or time.time() - hit[0] > 300:
        value = json.loads(secrets.get_secret_value(SecretId=secret_id)['SecretString'])
        hit = _secret_cache[secret_id] = (time.time(), value)
    return hit[1].get(field) or ''


def job_id_for(pragati_ref: str) -> str:
    """Deterministic, so a repeated request for the same recording finds its job."""
    return 'eval-' + hashlib.sha256(f'pragati:{pragati_ref}'.encode()).hexdigest()[:12]


def now_iso() -> str:
    return datetime.utcnow().isoformat()


def response(code: int, body: dict) -> dict:
    return {'statusCode': code, 'headers': {'Content-Type': 'application/json'},
            'body': json.dumps(body, ensure_ascii=False, default=_json_default)}


def _json_default(v):
    if isinstance(v, Decimal):
        return int(v) if v == int(v) else float(v)
    raise TypeError(type(v))


def get_job(job_id: str):
    items = table.query(KeyConditionExpression='evaluation_id = :e',
                        ExpressionAttributeValues={':e': job_id})['Items']
    items = [i for i in items if i.get('source') == 'pragati']
    return items[0] if items else None


def update(item: dict, **fields):
    names, values, sets = {}, {}, []
    for n, (k, v) in enumerate(fields.items()):
        names[f'#k{n}'] = k
        values[f':v{n}'] = v
        sets.append(f'#k{n} = :v{n}')
    table.update_item(Key={'evaluation_id': item['evaluation_id'], 'created_at': item['created_at']},
                      UpdateExpression='SET ' + ', '.join(sets),
                      ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    item.update(fields)


# ── Masking: no customer name, PAN or mobile outside the transcript ───────────
_MOBILE  = re.compile(r'(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)')
_AADHAAR = re.compile(r'(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)')
_PAN     = re.compile(r'\b[A-Z]{5}\d{4}[A-Z]\b')
_NOT_A_NAME = {'not stated', 'not known', 'not given', 'n/a', 'na', 'unknown', ''}
# Part of a phone number next to the words that introduce one ("partial digits: 825307").
_PARTIAL_NUMBER = re.compile(r'((?:mobile|phone|number|no\.|digits|नंबर|नम्बर|मोबाइल|फोन)\W{0,12})((?:\d[\s-]?){5,9}\d)(?!\d)', re.I)

# Names are heard in Devanagari but the model writes notes in English
# ("जगदीश" -> "Jagdish", "सुनील राय" -> "Sunil Ray"): match across scripts.
_DEV = dict(zip('कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसहळ',
                ['k', 'kh', 'g', 'gh', 'n', 'ch', 'chh', 'j', 'jh', 'n', 't', 'th', 'd', 'dh', 'n', 't', 'th', 'd',
                 'dh', 'n', 'p', 'ph', 'b', 'bh', 'm', 'y', 'r', 'l', 'v', 'sh', 'sh', 's', 'h', 'l']))
_MATRA = {'ा': 'a', 'ि': 'i', 'ी': 'i', 'ु': 'u', 'ू': 'u', 'े': 'e', 'ै': 'ai', 'ो': 'o', 'ौ': 'au', 'ृ': 'ri', 'ॅ': 'e', 'ॉ': 'o'}
_VOWEL = {'अ': 'a', 'आ': 'a', 'इ': 'i', 'ई': 'i', 'उ': 'u', 'ऊ': 'u', 'ए': 'e', 'ऐ': 'ai', 'ओ': 'o', 'औ': 'au', 'ऋ': 'ri'}
_WORD = re.compile(r'[A-Za-z]+|[ऀ-ॿ]+')


def _latin(word: str) -> str:
    """Devanagari -> rough Latin (inherent 'a', final schwa dropped); Latin unchanged."""
    if not re.search(r'[ऀ-ॿ]', word):
        return word
    out, i = [], 0
    while i < len(word):
        ch, nxt = word[i], word[i + 1:i + 2]
        if ch in _DEV:
            out.append(_DEV[ch])
            if nxt not in _MATRA and nxt not in ('्', '़') and i + 1 < len(word):
                out.append('a')
        elif ch in _MATRA:
            out.append(_MATRA[ch])
        elif ch in _VOWEL:
            out.append(_VOWEL[ch])
        elif ch in 'ंँ':
            out.append('n')
        i += 1
    return ''.join(out)


def _norm(word: str) -> str:
    w = _latin(word).lower()
    for a, b in (('aa', 'a'), ('ee', 'i'), ('oo', 'u'), ('w', 'v'), ('ph', 'f'), ('chh', 'c'), ('ch', 'c'),
                 ('sh', 's'), ('kh', 'k'), ('gh', 'g'), ('th', 't'), ('dh', 'd'), ('bh', 'b'), ('jh', 'j'), ('z', 'j')):
        w = w.replace(a, b)
    return w


def _skeleton(word: str) -> str:
    s = re.sub(r'[aeiouhy]', '', _norm(word))
    return re.sub(r'(.)\1+', r'\1', s)


def _is_name(token: str, part: str) -> bool:
    import difflib
    if re.fullmatch(r'[A-Za-z]+', token) and not token[0].isupper():
        return False                                   # names in English notes are capitalised
    a, b = _norm(token), _norm(part)
    if len(a) < 3:
        return False
    sk = _skeleton(part)
    return (len(sk) >= 3 and _skeleton(token) == sk) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def mask(text, names=()):
    if not text:
        return text
    text = _MOBILE.sub('[mobile]', str(text))
    text = _AADHAAR.sub('[id]', text)
    text = _PAN.sub('[pan]', text)
    text = _PARTIAL_NUMBER.sub(lambda m: m.group(1) + '[mobile]', text)
    for name in names:
        text = text.replace(name, '[customer]')
    firsts = {n.split()[0] for n in names if n.split()}
    rest = {p for n in names for p in n.split()[1:]}
    if not firsts:
        return text
    out, last, prev_masked = [], 0, False
    for m in _WORD.finditer(text):
        tok, gap = m.group(), text[last:m.start()]
        hit = any(_is_name(tok, p) for p in firsts)
        # A surname ("Ray" / "Rai" for "राय") only right after a masked first name,
        # so "Ray of light" or a common surname elsewhere is left alone.
        if not hit and prev_masked and gap.strip() == '':
            hit = any(_is_name(tok, p) or (_skeleton(p) and _skeleton(tok) == _skeleton(p)) for p in rest)
        out.append(gap + ('[customer]' if hit else tok))
        prev_masked = hit
        last = m.end()
    out.append(text[last:])
    return re.sub(r'\[customer\](\s*\[customer\])+', '[customer]', ''.join(out))


def customer_names(*headers) -> list:
    """The customer's name as the evaluation heard it, in every spelling it gave
    ("जगदीश (Jagdish)" -> जगदीश and Jagdish): each full name and its first word."""
    parts = set()
    for header in headers:
        heard = str((header or {}).get('customer_name') or '').replace('(from audio)', '')
        for name in [re.sub(r'\(.*?\)', '', heard)] + re.findall(r'\(([^)]*)\)', heard):
            name = name.strip()
            if name.lower() in _NOT_A_NAME:
                continue
            parts.add(name)
            parts.update(p for p in name.split()[:1] if len(p) >= 3)
    return sorted(parts, key=len, reverse=True)


def heard_header(item: dict) -> dict:
    """The header the model heard in the audio (raw outputs) — the customer's name
    lives here even when the stored header carries only what the request gave."""
    try:
        raw = json.loads(s3.get_object(Bucket=REPORTS_BUCKET,
                                       Key=f"evaluations/{item['evaluation_id']}/raw-model-outputs.json")['Body'].read())
        return raw.get('header') or {}
    except Exception:  # noqa: BLE001 — older or not-evaluable results have none
        return {}


# ── Result in Pragati's format ────────────────────────────────────────────────
def _transcript_text(transcript: dict, result: dict) -> str:
    segs = transcript.get('segments') or []
    roles = result.get('segment_roles') or []
    if not segs:
        return transcript.get('transcript', '')
    lines = []
    for n, s in enumerate(segs):
        who = (roles[n] if len(roles) == len(segs) and roles[n] else None) or s.get('speaker') or ''
        t = int(float(s.get('start') or 0))
        lines.append(f"[{t // 60:02d}:{t % 60:02d}] {who}: {s.get('text', '').strip()}")
    return '\n'.join(lines)


def build_result(item: dict) -> dict:
    out = {
        'pragati_ref': item['pragati_ref'], 'job_id': item['evaluation_id'],
        'status': 'failed', 'recording_type': item['recording_type'],
        'matrix_version': item['matrix_version'], 'model': None,
        'transcribe_engine': 'amazon-transcribe', 'duration_sec': None, 'transcript': None,
        'items': [], 'total': None, 'verdict': None, 'error': None,
    }
    status = item.get('status')
    transcript = {}
    if item.get('transcript_s3_key'):
        try:
            transcript = json.loads(s3.get_object(Bucket=TRANSCRIPTS_BUCKET, Key=item['transcript_s3_key'])['Body'].read())
        except Exception as e:  # noqa: BLE001 — a missing transcript must not block the result
            print(f"transcript not readable: {e}")
    if status in FAILED_STATES or not item.get('result_s3_key'):
        out['error'] = str(item.get('error_message') or 'Processing failed')[:500]
        if transcript:
            out['transcript'] = _transcript_text(transcript, {})
        return out

    result = json.loads(s3.get_object(Bucket=REPORTS_BUCKET, Key=item['result_s3_key'])['Body'].read())
    names = customer_names(result.get('header'), heard_header(item))
    if result.get('not_evaluable'):
        # Not scored on purpose — e.g. a "BCM PD" that is really an interview, or
        # (live mode) a recording outside the length / same-day rule. Say why;
        # never send a scorecard of zeros as if it had been marked.
        out.update({
            'status': 'done', 'verdict': 'fail', 'not_evaluable': True,
            'grade': item.get('grade_band') or 'NOT EVALUABLE',
            'reason': mask(result.get('verdict'), names),
            'model': result.get('evaluator_model'), 'duration_sec': result.get('duration_seconds'),
            'transcript': _transcript_text(transcript, result) if transcript else None,
            'recording_valid': (result.get('validity') or {}).get('valid'),
        })
        return out
    rubric = scorecards.config(item['call_type'], item['scorecard_version'])
    marks = {i['id']: i for i in result.get('items') or []}
    items = []
    for c in rubric['criteria']:
        m = marks.get(c['id'], {})
        evidence = m.get('evidence')
        if isinstance(evidence, list):
            evidence = ' | '.join(str(e) for e in evidence)
        items.append({
            'code': c['id'], 'section': rubric['section_names'].get(c['sec'], c['sec']),
            'label': c['text'], 'must': bool(c['must']),
            'result': m.get('score') or 'No', 'score': m.get('pts_scored', 0), 'max': c['pts'],
            'evidence': mask(evidence, names) or None, 'note': mask(m.get('note'), names) or None,
        })
    scoring = result.get('scoring') or {}
    durations = [float(s.get('end') or 0) for s in transcript.get('segments') or []]
    out.update({
        'status': 'done',
        'model': result.get('evaluator_model'),
        'duration_sec': result.get('duration_seconds') or (int(max(durations)) + 1 if durations else None),
        'transcript': _transcript_text(transcript, result) if transcript else None,
        'items': items,
        'total': {'score': scoring.get('total_score'), 'max': scoring.get('total_applicable') or 100},
        'verdict': 'pass' if str(scoring.get('grade', '')).upper() in ('ACCEPTED', 'EXCELLENT') else 'fail',
        'must_failed': [f['id'] if isinstance(f, dict) else f for f in scoring.get('must_failures') or []],
        'grade': scoring.get('grade'),
        'recording_valid': (result.get('validity') or {}).get('valid'),
        'red_flags': [{'code': f.get('code'), 'title': mask(f.get('title'), names)}
                      for f in result.get('red_flags') or []],
        'needs_review': bool(result.get('needs_review')),
    })
    return out


# ── HMAC signing (our callbacks) and checking (mock receiver) ─────────────────
def sign(body: bytes, key: str, ts: str) -> str:
    return hmac.new(key.encode(), ts.encode() + b'.' + body, hashlib.sha256).hexdigest()


def verify(body: bytes, key: str, ts: str, signature: str, now: float = None) -> bool:
    try:
        if abs((now or time.time()) - int(ts)) > SIGNATURE_MAX_AGE:
            return False
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(sign(body, key, ts), signature or '')


def next_retry(first_failed_at: float, attempts: int, now: float):
    """When to retry after the attempts-th failed attempt, or None once 24 h have passed."""
    delay = RETRY_DELAYS[attempts - 1] if attempts <= len(RETRY_DELAYS) else 3600
    at = now + delay
    return None if at - first_failed_at > RETRY_WINDOW else at


def send_callback(item: dict, now: float):
    payload = build_result(item)
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=_json_default).encode('utf-8')
    ts = str(int(now))
    req = urllib.request.Request(CALLBACK_URL, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'X-Signature-Timestamp': ts,
        'X-Signature': sign(body, secret(HMAC_SECRET_ID, 'hmac_secret'), ts)})
    attempts = int(item.get('callback_attempts') or 0) + 1
    first = float(item.get('callback_first_failed_at') or now)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:  # noqa: BLE001 — timeout / connection: retry
        code, err = None, str(e)[:200]
    if code is not None and 200 <= code < 300:
        update(item, callback_status='DELIVERED', callback_attempts=attempts, callback_delivered_at=now_iso(),
               callback_http=code)
        print(f"callback {item['evaluation_id']} -> {code} delivered")
        return
    if code in (400, 401, 403, 404, 409, 413, 422):
        update(item, callback_status='REJECTED', callback_attempts=attempts, callback_http=code)
        print(f"callback {item['evaluation_id']} -> {code} REJECTED (no retry)")
        return
    retry_at = next_retry(first, attempts, now)
    update(item, callback_status='RETRY' if retry_at else 'GAVE_UP', callback_attempts=attempts,
           callback_first_failed_at=Decimal(str(first)), callback_next_at=Decimal(str(retry_at or 0)),
           callback_http=code or 0)
    print(f"callback {item['evaluation_id']} -> {code or err} retry at {retry_at}")


# ── API routes ────────────────────────────────────────────────────────────────
def authorised(event) -> bool:
    headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
    key = secret(API_KEY_SECRET_ID, 'api_key')
    return bool(key) and hmac.compare_digest(headers.get('x-api-key', ''), key)


def source_ip_ok(event) -> bool:
    ip = ((event.get('requestContext') or {}).get('http') or {}).get('sourceIp', '')
    return not ALLOWED_SOURCE_IPS or ip in ALLOWED_SOURCE_IPS


def validate(body: dict):
    ref = str(body.get('pragati_ref') or '').strip()
    rtype = str(body.get('recording_type') or '').strip().lower()
    version = str(body.get('matrix_version') or '').strip().upper()
    url = str(body.get('audio_url') or '').strip()
    if not ref or len(ref) > 100 or not re.fullmatch(r'[A-Za-z0-9._:-]+', ref):
        return 'pragati_ref is required (letters, digits, - _ . : ; at most 100)'
    if rtype not in CALL_TYPES:
        return f'recording_type must be one of {sorted(CALL_TYPES)}'
    if (rtype, version) not in MATRIX_VERSIONS:
        ok = sorted(v for t, v in MATRIX_VERSIONS if t == rtype)
        return f'matrix_version {version or "(missing)"} is not supported for {rtype}; supported: {ok}'
    if not url.lower().startswith('https://'):
        return 'audio_url must be an https link'
    host = urllib.parse.urlparse(url).hostname or ''
    if ALLOWED_AUDIO_HOSTS and not any(host == h or host.endswith('.' + h) for h in ALLOWED_AUDIO_HOSTS):
        return 'audio_url host is not allowed'
    return None


def create_job(event, context, fixed_type=None):
    try:
        body = json.loads(event.get('body') or '{}')
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return response(400, {'error': 'body must be a JSON object'})
    if fixed_type:
        sent = str(body.get('recording_type') or '').strip().lower()
        if sent and sent != fixed_type:
            return response(400, {'error': f'this endpoint is for {fixed_type}; recording_type {sent} was sent'})
        body['recording_type'] = fixed_type
    problem = validate(body)
    if problem:
        return response(400, {'error': problem})
    ref, rtype = body['pragati_ref'].strip(), body['recording_type'].strip().lower()
    version = body['matrix_version'].strip().upper()
    job_id = job_id_for(ref)
    existing = get_job(job_id)
    if existing:
        return response(200, {'job_id': job_id, 'pragati_ref': ref, 'status': public_status(existing),
                              'duplicate': True})
    item = {
        'evaluation_id': job_id, 'created_at': now_iso(), 'source': 'pragati',
        'pragati_ref': ref, 'recording_type': rtype, 'matrix_version': version,
        'call_type': CALL_TYPES[rtype], 'scorecard_version': MATRIX_VERSIONS[(rtype, version)],
        'language_code': str(body.get('language') or 'hi-IN'), 'application_id': f'PRAGATI-{job_id[5:]}',
        # No customer_name: Pragati sends none, and the evaluation must record the
        # name it hears so that it can be masked in what we return.
        'status': 'RECEIVED', 'callback_status': 'PENDING',
        'callback_attempts': 0,
        'expires_at': int(time.time()) + (RETENTION_DAYS + 1) * 86400,   # DynamoDB TTL backstop
    }
    table.put_item(Item=item, ConditionExpression='attribute_not_exists(evaluation_id)')
    # The download link is not stored anywhere: it goes only into this async call.
    lam.invoke(FunctionName=context.function_name, InvocationType='Event', Payload=json.dumps({
        'action': 'ingest', 'job_id': job_id, 'created_at': item['created_at'],
        'audio_url': body['audio_url'].strip(), 'content_type': str(body.get('content_type') or '')}).encode())
    print(f"job {job_id} accepted for {rtype} {version}")
    return response(202, {'job_id': job_id, 'pragati_ref': ref, 'status': 'accepted'})


def public_status(item: dict) -> str:
    if item.get('status') in FAILED_STATES:
        return 'failed'
    if item.get('status') in DONE_STATES and item.get('result_s3_key'):
        return 'done'
    return 'processing'


def get_result(event, fixed_type=None):
    job_id = ((event.get('pathParameters') or {}).get('job_id') or '').strip()
    item = get_job(job_id) if re.fullmatch(r'eval-[0-9a-f]{12}', job_id) else None
    if item and fixed_type and item.get('recording_type') != fixed_type:
        item = None
    if not item:
        return response(404, {'error': 'unknown job_id'})
    if public_status(item) == 'processing':
        return response(200, {'pragati_ref': item['pragati_ref'], 'job_id': job_id, 'status': 'processing'})
    return response(200, build_result(item))


def mock_callback(event):
    raw = event.get('body') or ''
    body = raw.encode('utf-8') if not event.get('isBase64Encoded') else __import__('base64').b64decode(raw)
    h = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
    if not verify(body, secret(HMAC_SECRET_ID, 'hmac_secret'), h.get('x-signature-timestamp'), h.get('x-signature')):
        print('mock-callback: BAD SIGNATURE')
        return response(401, {'error': 'bad signature'})
    p = json.loads(body)
    print(f"mock-callback OK: ref={p.get('pragati_ref')} job={p.get('job_id')} status={p.get('status')} "
          f"total={p.get('total')} verdict={p.get('verdict')} items={len(p.get('items') or [])} "
          f"transcript_chars={len(p.get('transcript') or '')} error={p.get('error')}")
    return response(200, {'received': p.get('pragati_ref')})


# ── Ingest: download the audio, start the existing pipeline ───────────────────
def _sniff(head: bytes):
    if head[:3] == b'ID3' or head[:2] in (b'\xff\xfb', b'\xff\xf3', b'\xff\xf2'):
        return 'mp3'
    if head[:2] in (b'\xff\xf1', b'\xff\xf9'):
        return 'aac'
    if head[:4] == b'RIFF':
        return 'wav'
    if head[4:8] == b'ftyp':
        return 'm4a'
    if head[:4] == b'OggS':
        return 'ogg'
    if head[:4] == b'fLaC':
        return 'flac'
    if head[:5] == b'#!AMR':
        return 'amr'
    return None


def ingest(event):
    item = get_job(event['job_id'])
    if not item or item.get('status') != 'RECEIVED':
        return
    try:
        update(item, status='DOWNLOADING')
        req = urllib.request.Request(event['audio_url'], headers={'User-Agent': 'bellblaze-audio-pd/1.0'})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read(MAX_AUDIO_BYTES + 1)
            header_type = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if len(data) > MAX_AUDIO_BYTES:
            raise ValueError(f'audio is larger than {MAX_AUDIO_BYTES // (1024 * 1024)} MB')
        if len(data) < 1024:
            raise ValueError('audio file is empty or too small')
        ctype = (event.get('content_type') or header_type).lower()
        ext = CONTENT_TYPES.get(ctype) or _sniff(data[:12])
        if not ext:
            raise ValueError(f'unsupported audio type {ctype or "(none)"}')
        key = f"recordings/pragati/{item['evaluation_id']}.{ext}"
        s3.put_object(Bucket=RECORDINGS_BUCKET, Key=key, Body=data)
        convert = ext in NEEDS_CONVERSION
        update(item, recording_s3_key=key, audio_bytes=len(data),
               status='PREPROCESSING' if convert else 'TRANSCRIBING')
        payload = {'evaluation_id': item['evaluation_id'], 'created_at': item['created_at'],
                   'recording_s3_key': key, 'application_id': item['application_id'],
                   'call_type': item['call_type'], 'language_code': item['language_code'],
                   'scorecard_version': item['scorecard_version']}
        lam.invoke(FunctionName=PREPROCESSING_LAMBDA if convert else TRANSCRIPTION_LAMBDA,
                   InvocationType='Event', Payload=json.dumps(payload).encode())
        print(f"job {item['evaluation_id']}: {len(data)} bytes .{ext} -> {'preprocessing' if convert else 'transcription'}")
    except Exception as e:  # noqa: BLE001 — reported to Pragati as a failed job
        print(f"job {item['evaluation_id']}: ingest failed: {e}")
        update(item, status='FAILED', error_message=f'Audio download failed: {e}'[:500])


# ── Tick: callbacks, retries, audio deletion, 7-day purge ─────────────────────
def _delete_prefix(bucket: str, prefix: str):
    keys = [{'Key': o['Key']} for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=prefix)
            for o in page.get('Contents', [])]
    for i in range(0, len(keys), 1000):
        s3.delete_objects(Bucket=bucket, Delete={'Objects': keys[i:i + 1000]})


def delete_audio(item: dict):
    for key in {item.get('recording_s3_key'), item.get('recording_s3_key_processed')} - {None, ''}:
        s3.delete_object(Bucket=RECORDINGS_BUCKET, Key=key)
    _delete_prefix(TRANSCRIPTS_BUCKET, f"transcribe-jobs/{item['evaluation_id']}/")
    update(item, audio_deleted_at=now_iso())


def purge(item: dict):
    eid = item['evaluation_id']
    delete_audio(item)
    _delete_prefix(TRANSCRIPTS_BUCKET, f'transcripts/{eid}/')
    _delete_prefix(REPORTS_BUCKET, f'evaluations/{eid}/')
    if item.get('excel_s3_key'):
        s3.delete_object(Bucket=REPORTS_BUCKET, Key=item['excel_s3_key'])
    table.delete_item(Key={'evaluation_id': eid, 'created_at': item['created_at']})


def claim(item: dict, now: float) -> bool:
    """One tick at a time per job: a short lease so overlapping ticks never double-send."""
    try:
        table.update_item(
            Key={'evaluation_id': item['evaluation_id'], 'created_at': item['created_at']},
            UpdateExpression='SET callback_lease = :until',
            ConditionExpression='attribute_not_exists(callback_lease) OR callback_lease < :now',
            ExpressionAttributeValues={':until': Decimal(str(now + 120)), ':now': Decimal(str(now))})
        return True
    except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def tick():
    now = time.time()
    items, kw = [], {'FilterExpression': Attr('source').eq('pragati')}
    while True:
        r = table.scan(**kw)
        items += r['Items']
        if 'LastEvaluatedKey' not in r:
            break
        kw['ExclusiveStartKey'] = r['LastEvaluatedKey']
    sent = deleted = purged = 0
    for item in items:
        try:
            created = datetime.fromisoformat(item['created_at']).replace(tzinfo=timezone.utc).timestamp()
            if now - created > RETENTION_DAYS * 86400:
                purge(item)
                purged += 1
                continue
            state = public_status(item)
            if state == 'processing' and now - created > STUCK_AFTER_SECS:
                update(item, status='FAILED', error_message='Processing did not finish in time')
                state = 'failed'
            if state == 'processing':
                continue
            if not item.get('audio_deleted_at'):
                delete_audio(item)
                deleted += 1
            due = item.get('callback_status') in ('PENDING', 'RETRY') and \
                float(item.get('callback_next_at') or 0) <= now
            if due and CALLBACK_URL and claim(item, now):
                send_callback(item, now)
                sent += 1
        except Exception as e:  # noqa: BLE001 — one bad job must not stop the others
            print(f"tick: {item.get('evaluation_id')}: {e}")
    print(f"tick: {len(items)} jobs, {sent} callbacks sent, {deleted} audio deleted, {purged} purged")


def lambda_handler(event, context):
    action = event.get('action')
    if action == 'ingest':
        return ingest(event)
    if action == 'tick' or event.get('source') == 'aws.events':
        return tick()
    route = event.get('routeKey', '')
    try:
        if route == 'POST /v1/mock-callback':
            return mock_callback(event) if MOCK_CALLBACK else response(404, {'error': 'not found'})
        if not source_ip_ok(event):
            return response(403, {'error': 'source IP not allowed'})
        if not authorised(event):
            return response(401, {'error': 'missing or invalid x-api-key'})
        if route == 'POST /v1/evaluations':
            return create_job(event, context)
        if route == 'GET /v1/evaluations/{job_id}':
            return get_result(event)
        m = re.fullmatch(r'(POST|GET) /v1/(bcm-pd|bm-fi|rcm-pd)/evaluations(/\{job_id\})?', route)
        if m and (m.group(1) == 'POST') != bool(m.group(3)):
            fixed = PATH_TYPES[m.group(2)]
            return create_job(event, context, fixed) if m.group(1) == 'POST' else get_result(event, fixed)
        return response(404, {'error': 'not found'})
    except Exception as e:  # noqa: BLE001
        print(f"error on {route}: {e}")
        return response(500, {'error': 'internal error'})
