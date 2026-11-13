# Haiku in another AWS account — go-live setup

Claude Haiku is enabled in account **288761766643**, not in the app account
**172873869063**. The evaluation Lambda reaches it by assuming a role there.
This needs to be done once, by someone with IAM rights in 288761766643.

## 1. In the Haiku account (288761766643): create the role

Name: `audio-pd-bedrock-invoke`

Trust policy (who may assume it — the app's Lambda role):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": { "AWS": "arn:aws:iam::172873869063:role/audio-pd-lambda-role-dev" },
    "Action": "sts:AssumeRole"
  }]
}
```

Permissions policy (call Haiku through its inference profile):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
    "Resource": [
      "arn:aws:bedrock:*:288761766643:inference-profile/global.anthropic.claude-haiku-4-5-20251001-v1:0",
      "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0"
    ]
  }]
}
```

Model access for Claude Haiku 4.5 must be enabled in the Bedrock console of
that account (it already is: the local test version uses it).

## 2. In this repo: point the evaluator at it

```hcl
# terraform.tfvars (root module)
bedrock_model_id = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
bedrock_role_arn = "arn:aws:iam::288761766643:role/audio-pd-bedrock-invoke"
bedrock_region   = "ap-south-1"
evaluation_mode  = "test"   # "live" once Prodigee signs off the go-live criteria
```

Then rebuild the packages (`python create_evaluation_package.py`,
`python create_excel_package.py`) and deploy. The Lambda's own policy gets
`sts:AssumeRole` on that role automatically when `bedrock_role_arn` is set.
