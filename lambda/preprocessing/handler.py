"""
Preprocessing Lambda — Prodigee Finance V2.1
Converts recordings Transcribe cannot read, then starts transcription.

Key behaviour:
- Invoked by the API (POST /upload/complete) for formats Transcribe cannot
  process (aac, opus, wma, 3gp, caf) with the evaluation's keys in the payload
- Uses ffmpeg (/opt/bin/ffmpeg from Lambda layer) to convert to MP3, uploads
  the MP3 next to the original and triggers transcription on the MP3
- Passes call_type, application_id, language_code to transcription Lambda
- On failure the evaluation is marked FAILED with the reason, never left stuck
- S3 upload events are acknowledged and ignored: POST /upload/complete is the
  one place transcription starts, so nothing is transcribed twice. (This S3
  path once looked the record up with scan(Limit=5), which only reads the
  first 5 items of the table, so it never found it and converted nothing.)
"""
import json, boto3, os, subprocess, tempfile
from datetime import datetime

s3_client    = boto3.client('s3')
dynamodb     = boto3.resource('dynamodb')
lambda_client = boto3.client('lambda')

RECORDINGS_BUCKET = os.environ['RECORDINGS_BUCKET']
DYNAMODB_TABLE    = os.environ['DYNAMODB_TABLE']
FFMPEG_PATH       = '/opt/bin/ffmpeg'

# Formats Transcribe accepts natively
NATIVE_FORMATS = {'mp3', 'wav', 'm4a', 'mp4', 'ogg', 'flac', 'webm', 'amr'}
# Formats we accept from users but need conversion
NEEDS_CONVERSION = {'aac', 'opus', 'wma', '3gp', 'caf'}
# All accepted
ALL_FORMATS = NATIVE_FORMATS | NEEDS_CONVERSION


def convert_to_mp3(bucket: str, source_key: str) -> str:
    """
    Download source_key from S3, convert to MP3 via ffmpeg,
    upload as <base>_converted.mp3, return new S3 key.
    """
    ext = source_key.rsplit('.', 1)[-1].lower()
    with tempfile.TemporaryDirectory() as tmp:
        input_path  = os.path.join(tmp, f'input.{ext}')
        output_path = os.path.join(tmp, 'output.mp3')

        print(f"Downloading {source_key} for conversion...")
        s3_client.download_file(bucket, source_key, input_path)
        print(f"Downloaded {os.path.getsize(input_path)/1024/1024:.1f} MB")

        cmd = [FFMPEG_PATH, '-y', '-i', input_path,
               '-codec:a', 'libmp3lame', '-qscale:a', '4', output_path]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise Exception(f"ffmpeg failed: {result.stderr[-500:]}")
        print(f"Converted to MP3: {os.path.getsize(output_path)/1024/1024:.1f} MB")

        base    = source_key.rsplit('.', 1)[0]
        new_key = f"{base}_converted.mp3"
        s3_client.upload_file(output_path, bucket, new_key)
        print(f"Uploaded MP3: {new_key}")
        return new_key


def lambda_handler(event, context):
    print(f"Preprocessing event: {json.dumps(event)}")

    if 'Records' in event:
        for record in event['Records']:
            print(f"S3 upload {record['s3']['object']['key']}: nothing to do — "
                  f"POST /upload/complete starts conversion / transcription")
        return {'statusCode': 200, 'body': 'S3 event ignored'}

    evaluation_id = event['evaluation_id']
    created_at    = event['created_at']
    recording_key = event['recording_s3_key']
    table = dynamodb.Table(DYNAMODB_TABLE)
    key   = {'evaluation_id': evaluation_id, 'created_at': created_at}

    def set_status(status, extra_expr='', **values):
        table.update_item(
            Key=key,
            UpdateExpression='SET #s=:s' + extra_expr,
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':s': status, **values}
        )

    try:
        set_status('PREPROCESSING', ', preprocessing_started_at=:t', **{':t': datetime.utcnow().isoformat()})

        # Validate
        meta    = s3_client.head_object(Bucket=RECORDINGS_BUCKET, Key=recording_key)
        size_mb = meta['ContentLength'] / (1024 * 1024)
        ext     = recording_key.rsplit('.', 1)[-1].lower() if '.' in recording_key else ''
        if size_mb > 500:
            raise ValueError(f"File {size_mb:.0f} MB exceeds 500 MB limit")
        if ext not in ALL_FORMATS:
            raise ValueError(f"Format .{ext} not supported. Accepted: {sorted(ALL_FORMATS)}")
        print(f"File: {size_mb:.1f} MB, format: .{ext}")

        # Convert if needed
        actual_key = recording_key
        if ext in NEEDS_CONVERSION:
            print(f".{ext} needs conversion → MP3")
            actual_key = convert_to_mp3(RECORDINGS_BUCKET, recording_key)

        set_status('VALIDATED', ', preprocessing_completed_at=:t, recording_s3_key_processed=:k',
                   **{':t': datetime.utcnow().isoformat(), ':k': actual_key})

        # Trigger transcription
        tx_payload = {
            'evaluation_id':    evaluation_id,
            'recording_s3_key': actual_key,
            'created_at':       created_at,
            'application_id':   event.get('application_id'),
            'call_type':        event.get('call_type', 'AUTO_DETECT'),
            'language_code':    event.get('language_code', 'hi-IN'),
        }
        if event.get('scorecard_version'):
            tx_payload['scorecard_version'] = event['scorecard_version']
        resp = lambda_client.invoke(
            FunctionName=os.environ.get('TRANSCRIPTION_LAMBDA_NAME', 'audio-pd-transcription-dev'),
            InvocationType='Event',
            Payload=json.dumps(tx_payload).encode()
        )
        print(f"Transcription triggered: {resp['StatusCode']}")
        return {'statusCode': 200, 'body': 'OK'}

    except Exception as e:
        print(f"Preprocessing error: {e}")
        import traceback; traceback.print_exc()
        set_status('FAILED', ', error_message=:e', **{':e': f"Audio conversion failed: {e}"[:500]})
        return {'statusCode': 500, 'body': json.dumps({'error': str(e)})}
