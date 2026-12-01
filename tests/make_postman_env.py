"""
Make a Postman environment for testing the Pragati API in UAT.

Creates 12-hour download links to one sample recording per type (plus one AAC
file) in the UAT recordings bucket, and writes them with the API base URL into
tests/output/pragati-uat.postman_environment.json. Import that file and the
collection docs/postman/pragati-uat.postman_collection.json into Postman.

The API key is NOT written: paste it into the environment's "api_key" value
yourself (AWS console -> Secrets Manager -> audio-pd/pragati/uat/api-key ->
Retrieve secret value).

    python tests/make_postman_env.py
    python tests/make_postman_env.py --bcm eval-… --bm eval-… --rcm eval-…   # other recordings
"""
import argparse
import json
import os

import boto3

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_URL = 'https://n4690sebd4.execute-api.ap-south-1.amazonaws.com'
BUCKET, TABLE = 'audio-pd-recordings-dev', 'audio-pd-evaluations-dev'
CTYPES = {'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'mp4': 'audio/mp4', 'wav': 'audio/wav', 'aac': 'audio/aac',
          'ogg': 'audio/ogg', 'opus': 'audio/opus', 'amr': 'audio/amr', 'flac': 'audio/flac', 'webm': 'audio/webm'}
# Recordings Prodigee reviewed (Haiku corrections note, 09 Oct 2026).
DEFAULTS = {'bcm': 'eval-eb0628599a2b', 'bm': 'eval-ea596ec2d277', 'rcm': 'eval-7b68836e693b', 'aac': 'eval-2a766eee360b'}


def main():
    ap = argparse.ArgumentParser()
    for k, v in DEFAULTS.items():
        ap.add_argument(f'--{k}', default=v, help=f'evaluation id whose recording to use (default {v})')
    ap.add_argument('--hours', type=int, default=12)
    args = ap.parse_args()

    s = boto3.Session(region_name='ap-south-1')
    s3, table = s.client('s3'), s.resource('dynamodb').Table(TABLE)
    values = [{'key': 'base_url', 'value': BASE_URL, 'enabled': True},
              {'key': 'api_key', 'value': '', 'type': 'secret', 'enabled': True}]
    for name in DEFAULTS:
        eid = getattr(args, name)
        item = table.query(KeyConditionExpression='evaluation_id = :e',
                           ExpressionAttributeValues={':e': eid})['Items'][0]
        key = item['recording_s3_key'] if name == 'aac' else (item.get('recording_s3_key_processed') or item['recording_s3_key'])
        s3.head_object(Bucket=BUCKET, Key=key)
        url = s3.generate_presigned_url('get_object', Params={'Bucket': BUCKET, 'Key': key},
                                        ExpiresIn=args.hours * 3600)
        ctype = CTYPES.get(key.rsplit('.', 1)[-1].lower(), '')
        values += [{'key': f'audio_{name}', 'value': url, 'enabled': True},
                   {'key': f'type_{name}', 'value': ctype, 'enabled': True}]
        print(f'{name:4} {eid}  {key}  ({ctype})')

    out = os.path.join(REPO, 'tests', 'output', 'pragati-uat.postman_environment.json')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, 'w', encoding='utf-8') as f:
        json.dump({'name': 'Pragati UAT', 'values': values, '_postman_variable_scope': 'environment'}, f, indent=2)
    print(f'\nwrote {out}\nlinks valid {args.hours} h — import it in Postman, then paste the API key into api_key.')


if __name__ == '__main__':
    main()
