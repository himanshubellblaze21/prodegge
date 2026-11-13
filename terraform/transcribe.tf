# Custom vocabularies for Amazon Transcribe (Prodigee review M10): field terms
# Transcribe mishears — Prodigee, CRIF, CIBIL, BT, patta, JLG, lender names.
# Opt-in with enable_transcribe_vocabulary = true; the transcription Lambda
# uses them only when their names are set in its environment.
resource "aws_transcribe_vocabulary" "hindi" {
  count           = var.enable_transcribe_vocabulary ? 1 : 0
  vocabulary_name = "${var.project_name}-hi-${var.environment}"
  language_code   = "hi-IN"
  phrases         = compact(split("\n", replace(file("${path.module}/../transcribe-vocabulary/hi-IN.txt"), "\r", "")))
  tags            = var.tags
}

resource "aws_transcribe_vocabulary" "english" {
  count           = var.enable_transcribe_vocabulary ? 1 : 0
  vocabulary_name = "${var.project_name}-en-${var.environment}"
  language_code   = "en-IN"
  phrases         = compact(split("\n", replace(file("${path.module}/../transcribe-vocabulary/en-IN.txt"), "\r", "")))
  tags            = var.tags
}
