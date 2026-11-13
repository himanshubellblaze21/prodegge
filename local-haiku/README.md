# Local Haiku test version

Runs the app on this PC with **Claude Haiku** (Bedrock in a second AWS account)
as the evaluator, using the production pipeline code from `lambda/`, without
deploying anything.

| Piece | Where it runs |
|---|---|
| Frontend | locally, `http://localhost:3001` (same code as `frontend/`) |
| API | locally, `http://localhost:8787` (`server.py`) |
| Upload, transcription, transcripts | deployed pipeline, app account (172873869063) |
| Evaluation + Excel | locally: the production Lambda code in `lambda/` |
| LLM | Haiku via the `dev` profile (account 288761766643) |
| Haiku results | `local-haiku/data/` only, never written to AWS |

## Run

```powershell
aws sso login --profile dev            # Haiku account, when the SSO session expires
python local-haiku\server.py check     # both accounts + Haiku model reachable?
.\local-haiku\start.ps1                # opens API + UI windows
```

Re-score recordings the deployed app already transcribed (no upload needed):

```powershell
python local-haiku\server.py rescore eval-7b68836e693b eval-2b127687ec58
```

Prodigee's regression cases (their 7 reviewed recordings, 42 expected marks):

```powershell
python tests\haiku_regression.py            # score all 7 with Haiku, then report
python tests\haiku_regression.py --no-run   # report on the last results
```

Settings (env vars): `HAIKU_AWS_PROFILE` (default `dev`), `HAIKU_REGION`
(`ap-south-1`), `HAIKU_MODEL_ID` (`global.anthropic.claude-haiku-4-5-20251001-v1:0`),
`HAIKU_MAX_PARALLEL` (2), `HAIKU_PORT` (8787), `APP_AWS_PROFILE` (default creds),
`EVALUATION_MODE` (`test` scores invalid recordings anyway; `live` answers
"Record / call again").

## Evaluator rules

The rules Haiku follows are production code now:
`lambda/evaluation/evaluator_rules.md`, sent as the system prompt on every call.
They cover Prodigee's corrections (M1–M10, R1, the glossary) and the earlier
Haiku fixes. Every result records `prompt_version` (a hash of that file) and
`evaluator_model`, as Prodigee asked for each re-test.

`HAIKU_INSTRUCTIONS=<file>` adds a further instruction file on top, for trying
out changes before they go into the rulebook.

## Reliability

- **Network drops:** if AWS can't be reached (Wi-Fi drop, DNS failure), a job
  waits up to 15 minutes (`HAIKU_NETWORK_WAIT`) for the connection, then retries
  the same step. No scoring pass is skipped.
- **Outage longer than that:** the run is thrown away and re-run once. If that
  also fails, the evaluation shows **FAILED** with a "no internet connection"
  message and no partial score.
- **Haiku login expired:** **FAILED** with "run aws sso login --profile dev".
  Then re-score.
- **Excel step failed after scoring:** the Excel file alone is rebuilt (3 tries).
- **Server stopped mid-job** (window closed, PC restarted): on the next start,
  unfinished evaluations are re-run automatically.
- **Timing:** an upload takes about 10–15 minutes in total. Transcription in the
  cloud is 3–5 minutes, and Haiku scoring is about 6–10 minutes. At most 2
  evaluations score at once (`HAIKU_MAX_PARALLEL`); others queue.

## Notes

- The Haiku UI lists only Haiku-scored evaluations. Downloads are named `..._HAIKU.xlsx`.
- A **new upload** from the Haiku UI goes through the real pipeline, so it is
  also scored in the cloud by the deployed model and appears in the live app's
  history. To keep the live history clean, use `rescore` on existing recordings.
- PDF download is unavailable here: Windows Application Control on this PC
  blocks the `uharfbuzz` DLL the PDF renderer needs. Use the Excel scorecard.
- Token usage per evaluation is recorded in `data/<eval-id>/record.json` (`haiku_usage`).

## Remove the Haiku test version

Close the two windows and delete this `local-haiku/` folder.
