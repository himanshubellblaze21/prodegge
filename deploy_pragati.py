"""
Create / update the Pragati integration in one AWS account (default: the Bell
Blaze sandbox, UAT). Safe to re-run: every step checks what already exists.

    python deploy_pragati.py              # UAT in the current AWS credentials' account
    python deploy_pragati.py --code-only  # just redeploy lambda/pragati/handler.py

Creates: two Secrets Manager secrets (API key Pragati sends us; HMAC secret for
our callbacks), the audio-pd-pragati-<env> Lambda, the audio-pd-pragati-<stage>
HTTP API (POST/GET /v1/evaluations, POST /v1/mock-callback), a 1-minute
EventBridge tick, DynamoDB TTL on expires_at, and the role permission to read
the two secrets. Secret values are generated here and never printed.
"""
import argparse, io, json, os, secrets as pysecrets, time, zipfile
import boto3

from create_excel_package import add_scorecards, REPO

REGION, ENV, STAGE = 'ap-south-1', 'dev', 'uat'
ROLE = f'audio-pd-lambda-role-{ENV}'
FN = f'audio-pd-pragati-{ENV}'
API = f'audio-pd-pragati-{STAGE}'
RULE = f'audio-pd-pragati-tick-{ENV}'
KEY_SECRET, HMAC_SECRET = f'audio-pd/pragati/{STAGE}/api-key', f'audio-pd/pragati/{STAGE}/hmac-secret'

sess = boto3.Session(region_name=REGION)
account = sess.client('sts').get_caller_identity()['Account']
lam, apigw, events = sess.client('lambda'), sess.client('apigatewayv2'), sess.client('events')
sm, iam, ddb = sess.client('secretsmanager'), sess.client('iam'), sess.client('dynamodb')


def package() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        add_scorecards(z)
        z.write(os.path.join(REPO, 'lambda', 'pragati', 'handler.py'), 'handler.py')
    return buf.getvalue()


def ensure_secret(name, field):
    try:
        return sm.describe_secret(SecretId=name)['ARN']
    except sm.exceptions.ResourceNotFoundException:
        arn = sm.create_secret(Name=name, SecretString=json.dumps({field: pysecrets.token_urlsafe(32)}),
                               Description=f'Pragati integration ({STAGE}) — {field}')['ARN']
        print(f'secret created: {name}')
        return arn


def main(code_only, package_only=False):
    if package_only:            # for terraform/pragati.tf
        path = os.path.join(REPO, 'lambda', 'pragati', 'deployment-package.zip')
        with open(path, 'wb') as f:
            f.write(package())
        print(f'wrote {path}')
        return
    if code_only:
        lam.update_function_code(FunctionName=FN, ZipFile=package())
        lam.get_waiter('function_updated_v2').wait(FunctionName=FN)
        print(f'{FN}: code updated')
        return

    key_arn, hmac_arn = ensure_secret(KEY_SECRET, 'api_key'), ensure_secret(HMAC_SECRET, 'hmac_secret')
    iam.put_role_policy(RoleName=ROLE, PolicyName='audio-pd-pragati-secrets', PolicyDocument=json.dumps({
        'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow', 'Action': 'secretsmanager:GetSecretValue',
                                                'Resource': [key_arn, hmac_arn]}]}))
    role_arn = iam.get_role(RoleName=ROLE)['Role']['Arn']

    env = {'DYNAMODB_TABLE': f'audio-pd-evaluations-{ENV}', 'RECORDINGS_BUCKET': f'audio-pd-recordings-{ENV}',
           'TRANSCRIPTS_BUCKET': f'audio-pd-transcripts-{ENV}', 'REPORTS_BUCKET': f'audio-pd-reports-{ENV}',
           'API_KEY_SECRET_ID': KEY_SECRET, 'HMAC_SECRET_ID': HMAC_SECRET,
           'TRANSCRIPTION_LAMBDA_NAME': f'audio-pd-transcription-{ENV}',
           'PREPROCESSING_LAMBDA_NAME': f'audio-pd-preprocessing-{ENV}',
           'MOCK_CALLBACK_ENABLED': '1' if STAGE == 'uat' else '0', 'RETENTION_DAYS': '7', 'MAX_AUDIO_MB': '50'}
    try:
        cur = lam.get_function_configuration(FunctionName=FN)
        env = {**env, **{k: v for k, v in cur.get('Environment', {}).get('Variables', {}).items()
                         if k in ('CALLBACK_URL', 'ALLOWED_SOURCE_IPS', 'ALLOWED_AUDIO_HOSTS')}}
        lam.update_function_code(FunctionName=FN, ZipFile=package())
        lam.get_waiter('function_updated_v2').wait(FunctionName=FN)
        lam.update_function_configuration(FunctionName=FN, Environment={'Variables': env})
        print(f'{FN}: updated')
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(6):        # a new role permission takes a few seconds to apply
            try:
                lam.create_function(FunctionName=FN, Runtime='python3.12', Role=role_arn, Handler='handler.lambda_handler',
                                    Code={'ZipFile': package()}, Timeout=300, MemorySize=512,
                                    Environment={'Variables': env},
                                    Description='Pragati integration: requests, callbacks, retention',
                                    Tags={'Project': 'audio-pd', 'Environment': ENV})
                break
            except lam.exceptions.InvalidParameterValueException:
                time.sleep(10)
        print(f'{FN}: created')
    lam.get_waiter('function_active_v2').wait(FunctionName=FN)
    fn_arn = lam.get_function_configuration(FunctionName=FN)['FunctionArn']

    api = next((a for a in apigw.get_apis()['Items'] if a['Name'] == API), None)
    if not api:
        api = apigw.create_api(Name=API, ProtocolType='HTTP', Tags={'Project': 'audio-pd', 'Environment': STAGE},
                               Description='Pragati integration (system to system)')
        print(f'API created: {API}')
    api_id = api['ApiId']
    integ = next((i for i in apigw.get_integrations(ApiId=api_id)['Items'] if i.get('IntegrationUri') == fn_arn), None) \
        or apigw.create_integration(ApiId=api_id, IntegrationType='AWS_PROXY', IntegrationUri=fn_arn,
                                    PayloadFormatVersion='2.0', TimeoutInMillis=29000)
    have = {r['RouteKey'] for r in apigw.get_routes(ApiId=api_id)['Items']}
    routes = ['POST /v1/evaluations', 'GET /v1/evaluations/{job_id}', 'POST /v1/mock-callback']
    for t in ('bcm-pd', 'bm-fi', 'rcm-pd'):     # one endpoint per recording type
        routes += [f'POST /v1/{t}/evaluations', f'GET /v1/{t}/evaluations/{{job_id}}']
    for route in routes:
        if route not in have:
            apigw.create_route(ApiId=api_id, RouteKey=route, Target=f"integrations/{integ['IntegrationId']}")
    throttle = {'ThrottlingRateLimit': 10.0, 'ThrottlingBurstLimit': 20}
    if not any(s['StageName'] == '$default' for s in apigw.get_stages(ApiId=api_id)['Items']):
        apigw.create_stage(ApiId=api_id, StageName='$default', AutoDeploy=True, DefaultRouteSettings=throttle)
    else:
        apigw.update_stage(ApiId=api_id, StageName='$default', DefaultRouteSettings=throttle)
    try:
        lam.add_permission(FunctionName=FN, StatementId='apigw-invoke', Action='lambda:InvokeFunction',
                           Principal='apigateway.amazonaws.com',
                           SourceArn=f'arn:aws:execute-api:{REGION}:{account}:{api_id}/*/*')
    except lam.exceptions.ResourceConflictException:
        pass

    rule_arn = events.put_rule(Name=RULE, ScheduleExpression='rate(1 minute)', State='ENABLED',
                               Description='Pragati integration: callbacks, retries, retention')['RuleArn']
    events.put_targets(Rule=RULE, Targets=[{'Id': 'pragati', 'Arn': fn_arn, 'Input': json.dumps({'action': 'tick'})}])
    try:
        lam.add_permission(FunctionName=FN, StatementId='events-tick', Action='lambda:InvokeFunction',
                           Principal='events.amazonaws.com', SourceArn=rule_arn)
    except lam.exceptions.ResourceConflictException:
        pass

    ttl = ddb.describe_time_to_live(TableName=env['DYNAMODB_TABLE'])['TimeToLiveDescription']
    if ttl.get('TimeToLiveStatus') not in ('ENABLED', 'ENABLING'):
        ddb.update_time_to_live(TableName=env['DYNAMODB_TABLE'],
                                TimeToLiveSpecification={'Enabled': True, 'AttributeName': 'expires_at'})

    url = f'https://{api_id}.execute-api.{REGION}.amazonaws.com'
    print(f'\nAPI URL      : {url}')
    print(f'API key      : header x-api-key — value in Secrets Manager "{KEY_SECRET}"')
    print(f'HMAC secret  : Secrets Manager "{HMAC_SECRET}" (replace with the value Pragati gives by phone)')
    print(f'Callback URL : {env.get("CALLBACK_URL") or "(not set — results only via GET)"}')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--code-only', action='store_true')
    ap.add_argument('--package-only', action='store_true', help='only build lambda/pragati/deployment-package.zip')
    a = ap.parse_args()
    main(a.code_only, a.package_only)
