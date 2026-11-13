variable "aws_region" {
  description = "AWS region"
  type        = string
  default     = "ap-south-1"
}

variable "environment" {
  description = "Environment name (dev, uat, prod)"
  type        = string
  default     = "dev"
}

variable "project_name" {
  description = "Project name"
  type        = string
  default     = "audio-pd"
}

# ── Evaluator model ─────────────────────────────────────────────────────────
# Go-live on Claude Haiku: set bedrock_model_id to the Haiku inference profile
# and bedrock_role_arn to a role in the account where Haiku is enabled (see
# terraform/haiku-cross-account-role.md). The defaults keep the current model.
variable "bedrock_model_id" {
  description = "Bedrock model / inference profile the evaluator calls"
  type        = string
  default     = "apac.amazon.nova-pro-v1:0"
}

variable "bedrock_role_arn" {
  description = "Role in another account the evaluator assumes for Bedrock (empty = this account)"
  type        = string
  default     = ""
}

variable "bedrock_region" {
  description = "Region of the Bedrock endpoint (empty = the Lambda's region)"
  type        = string
  default     = ""
}

variable "evaluation_mode" {
  description = "live = invalid recordings get 'Record / call again' and are not scored; test = scored anyway"
  type        = string
  default     = "test"
}

variable "enable_transcribe_vocabulary" {
  description = "Create the Prodigee custom vocabularies (transcribe-vocabulary/) and use them"
  type        = bool
  default     = false
}

variable "tags" {
  description = "Common tags for all resources"
  type        = map(string)
  default = {
    Project     = "Audio PD Scoring"
    ManagedBy   = "Terraform"
    Owner       = "Himanshu Saini"
  }
}
