# Pragati integration — Prodigee's PRAGATI system sends recordings, we post the
# scorecard back (lambda/pragati/handler.py). System to system, no front end.
# Build the package first: python deploy_pragati.py --package-only
#
# Secret VALUES are never in Terraform: after apply, put the API key Pragati
# will send and the HMAC secret Pragati gives (by phone) into the two secrets.

locals {
  pragati_zip = "${path.module}/../lambda/pragati/deployment-package.zip"
}

resource "aws_secretsmanager_secret" "pragati_api_key" {
  name        = "${var.project_name}/pragati/${var.pragati_stage}/api-key"
  description = "Pragati integration (${var.pragati_stage}) — api_key Pragati sends as x-api-key"
  tags        = var.tags
}

resource "aws_secretsmanager_secret" "pragati_hmac" {
  name        = "${var.project_name}/pragati/${var.pragati_stage}/hmac-secret"
  description = "Pragati integration (${var.pragati_stage}) — hmac_secret for signing callbacks"
  tags        = var.tags
}

resource "aws_iam_role_policy" "pragati_secrets" {
  name = "${var.project_name}-pragati-secrets"
  role = aws_iam_role.lambda_role.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = [aws_secretsmanager_secret.pragati_api_key.arn, aws_secretsmanager_secret.pragati_hmac.arn]
    }]
  })
}

resource "aws_lambda_function" "pragati" {
  filename         = local.pragati_zip
  function_name    = "${var.project_name}-pragati-${var.environment}"
  role             = aws_iam_role.lambda_role.arn
  handler          = "handler.lambda_handler"
  runtime          = "python3.12"
  timeout          = 300
  memory_size      = 512
  source_code_hash = filebase64sha256(local.pragati_zip)

  environment {
    variables = {
      DYNAMODB_TABLE            = aws_dynamodb_table.evaluations.name
      RECORDINGS_BUCKET         = aws_s3_bucket.recordings.id
      TRANSCRIPTS_BUCKET        = aws_s3_bucket.transcripts.id
      REPORTS_BUCKET            = aws_s3_bucket.reports.id
      API_KEY_SECRET_ID         = aws_secretsmanager_secret.pragati_api_key.name
      HMAC_SECRET_ID            = aws_secretsmanager_secret.pragati_hmac.name
      TRANSCRIPTION_LAMBDA_NAME = aws_lambda_function.transcription.function_name
      PREPROCESSING_LAMBDA_NAME = aws_lambda_function.preprocessing.function_name
      CALLBACK_URL              = var.pragati_callback_url
      MOCK_CALLBACK_ENABLED     = var.pragati_stage == "uat" ? "1" : "0"
      ALLOWED_SOURCE_IPS        = var.pragati_allowed_source_ips
      RETENTION_DAYS            = "7"
      MAX_AUDIO_MB              = "50"
    }
  }

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "pragati" {
  name              = "/aws/lambda/${aws_lambda_function.pragati.function_name}"
  retention_in_days = 14
}

resource "aws_apigatewayv2_api" "pragati" {
  name          = "${var.project_name}-pragati-${var.pragati_stage}"
  protocol_type = "HTTP"
  description   = "Pragati integration (system to system)"
  tags          = var.tags
}

resource "aws_apigatewayv2_integration" "pragati" {
  api_id                 = aws_apigatewayv2_api.pragati.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.pragati.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}

# One endpoint per recording type (bcm-pd, bm-fi, rcm-pd) plus the generic one.
resource "aws_apigatewayv2_route" "pragati" {
  for_each = toset(concat(
    ["POST /v1/evaluations", "GET /v1/evaluations/{job_id}", "POST /v1/mock-callback"],
    flatten([for t in ["bcm-pd", "bm-fi", "rcm-pd"] : ["POST /v1/${t}/evaluations", "GET /v1/${t}/evaluations/{job_id}"]])
  ))
  api_id    = aws_apigatewayv2_api.pragati.id
  route_key = each.value
  target    = "integrations/${aws_apigatewayv2_integration.pragati.id}"
}

resource "aws_apigatewayv2_stage" "pragati" {
  api_id      = aws_apigatewayv2_api.pragati.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = 10
    throttling_burst_limit = 20
  }
}

resource "aws_lambda_permission" "pragati_api" {
  statement_id  = "apigw-invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pragati.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.pragati.execution_arn}/*/*"
}

# Every minute: send finished results, retry failed callbacks, delete processed
# audio, purge jobs older than 7 days.
resource "aws_cloudwatch_event_rule" "pragati_tick" {
  name                = "${var.project_name}-pragati-tick-${var.environment}"
  schedule_expression = "rate(1 minute)"
  description         = "Pragati integration: callbacks, retries, retention"
}

resource "aws_cloudwatch_event_target" "pragati_tick" {
  rule  = aws_cloudwatch_event_rule.pragati_tick.name
  arn   = aws_lambda_function.pragati.arn
  input = jsonencode({ action = "tick" })
}

resource "aws_lambda_permission" "pragati_tick" {
  statement_id  = "events-tick"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pragati.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.pragati_tick.arn
}

output "pragati_api_url" {
  value = aws_apigatewayv2_api.pragati.api_endpoint
}
