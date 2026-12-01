# Pragati ⇄ Bell Blaze audio evaluation — integration spec (UAT)

System to system. Pragati sends a recording; we transcribe it and score it
against the call type's matrix; we POST the scorecard back to Pragati, and
Pragati can also fetch it. One API for all three recording types — the type is
a field in the request.

| | UAT (Bell Blaze sandbox account) | Prod |
|---|---|---|
| Our API base URL | `https://n4690sebd4.execute-api.ap-south-1.amazonaws.com` | Prodigee-owned AWS account — new URL at go-live |
| Our API key header | `x-api-key: <key>` — one key per environment, given by phone | same |
| Pragati webhook (results) | `https://dev.prodigeefinance.com/webhooks/bellblaze/evaluations` | `https://app.prodigeefinance.com/webhooks/bellblaze/evaluations` |
| Callback signature | `X-Signature-Timestamp`, `X-Signature` = hex HMAC-SHA256(`"<timestamp>.<raw body>"`), secret given by phone | same |

## 1. Pragati → us: score a recording

One endpoint per recording type — the path fixes the type and its matrix
(template). Same request, response and result format on all three:

| Recording | Send | Fetch the result |
|---|---|---|
| BCM Physical PD | `POST /v1/bcm-pd/evaluations` | `GET /v1/bcm-pd/evaluations/{job_id}` |
| BM Audio FI | `POST /v1/bm-fi/evaluations` | `GET /v1/bm-fi/evaluations/{job_id}` |
| RCM Audio PD | `POST /v1/rcm-pd/evaluations` | `GET /v1/rcm-pd/evaluations/{job_id}` |

On these, `recording_type` may be left out; if sent it must match the path
(a mismatch is 400, so a recording is never scored on the wrong template).
Each GET finds only its own type's jobs (others: 404). The generic
`POST /v1/evaluations` / `GET /v1/evaluations/{job_id}` with `recording_type`
in the body works too. All results go to the one Pragati webhook;
`recording_type` in the result says which template it was scored on.

Header `x-api-key` · JSON body:

```json
{"pragati_ref": "7f9c2b1e-1111-4a2b-9c3d-abcdef012345",
 "recording_type": "bm_fi | bcm_pd | rcm_pd",
 "matrix_version": "V2.1",
 "audio_url": "https://… (valid 15 minutes)",
 "content_type": "audio/mpeg",
 "language": "hi-IN"}
```

- `matrix_version`: `bm_fi` V2.1 · `rcm_pd` V2.1 · `bcm_pd` V2.1 or V2.2. Anything else → 400.
- `audio_url` must be https. We download it within seconds into our own working
  bucket and never store the link. Max 50 MB. Formats: mp3, m4a/mp4, wav, ogg,
  flac, webm, amr, and aac / opus / 3gp (converted to MP3 first).
- `pragati_ref`: letters, digits, `- _ . :`, up to 100 characters (a UUID is ideal).

| Response | Meaning |
|---|---|
| `202 {"job_id": "eval-…", "pragati_ref": "…", "status": "accepted"}` | Accepted. |
| `200 {"job_id": "eval-…", "status": "processing\|done\|failed", "duplicate": true}` | Same `pragati_ref` sent again — nothing new is started; safe to retry. |
| `400 {"error": "…"}` | Bad body (wrong type / version / link). Do not retry. |
| `401` | Missing or wrong `x-api-key`. |
| `429` / `5xx` | Retry with backoff. |

## 2. Us → Pragati: the result (callback)

When a job finishes (done or failed) we `POST` to the Pragati webhook within
about a minute, signed as above. Body:

```json
{"pragati_ref": "<uuid you sent>", "job_id": "eval-…", "status": "done | failed",
 "recording_type": "bcm_pd", "matrix_version": "V2.2",
 "model": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
 "transcribe_engine": "amazon-transcribe", "duration_sec": 734,
 "transcript": "[00:00] Officer: …\n[00:07] Customer: …",
 "items": [{"code": "D5", "section": "Loans & Repayment",
            "label": "COMFORTABLE EMI — ASK the customer: …",
            "must": true, "result": "Half", "score": 2.0, "max": 4,
            "evidence": "<quote from the transcript>",
            "note": "Not said: EMI of the loan asked."}],
 "total": {"score": 48.0, "max": 100}, "verdict": "pass | fail",
 "grade": "ACCEPTED | EXCELLENT | NOT ACCEPTED", "must_failed": ["A2", "D5"],
 "recording_valid": false, "red_flags": [{"code": "PD-RF-4", "title": "…"}],
 "needs_review": false, "error": null}
```

- `items` lists **every** item of the matrix, in matrix order. `code` is the
  item number in Prodigee's own matrix (A1 … I3); `score` / `max` are matrix
  points (Yes = full, Half = half, No = 0); `result` is Yes / Half / No.
- `verdict`: `pass` = ACCEPTED or EXCELLENT (75+ and every MUST item fully
  covered); otherwise `fail`. `must_failed` lists the MUST items not fully covered.
- `recording_valid`: the matrix's length / same-day / audibility gate. In UAT
  every recording is scored in full and this field shows the gate result.
- Failed job: `status: "failed"`, `error` says why (e.g. link expired,
  unreadable audio), `items` empty, `total` and `verdict` null.
- No customer name, PAN, mobile or Aadhaar outside `transcript`: mobile / PAN /
  Aadhaar patterns and the customer's name are masked in `evidence`, `note` and
  `red_flags` (`[mobile]`, `[pan]`, `[id]`, `[customer]`).

**Retries** (as Pragati asked): 2xx → delivered. 400 / 401 / 404 → not retried
(we log it and tell you). 5xx or timeout → retried after 1, 5, 15 and 60
minutes, then hourly, for 24 hours. A repeat of the same `pragati_ref` must
return 200.

## 3. Pragati → us: fetch a result

`GET /v1/bcm-pd/evaluations/{job_id}` (or `/bm-fi/`, `/rcm-pd/`, or the
generic `/v1/evaluations/{job_id}`) · header `x-api-key`

- `200` with the same body as the callback once the job is done or failed;
  `200 {"status": "processing"}` while it runs; `404` for an unknown `job_id`.

## 4. Data handling

- Audio: copied from the link into our working bucket, **deleted as soon as the
  job finishes** (original and converted copy, and Transcribe's raw output).
- Transcript, scorecard and job record: **deleted after 7 days** (scheduled
  purge, with a DynamoDB TTL as a backstop).
- The download link is never stored.
- UAT: Bell Blaze sandbox AWS account, **test recordings only**. Prod: a
  separate Prodigee-owned AWS account (`terraform/pragati.tf` builds the same
  setup there).

## 5. Network

- No VPN. Our API checks the `x-api-key` on every call and can additionally be
  limited to Pragati's outbound IPs once Atanu sends them.
- Our callbacks leave from AWS Lambda without a fixed IP. The HMAC signature
  authenticates them. If Pragati needs a fixed IP to allowlist, we add a NAT
  gateway with an Elastic IP (a separate cost) — say so before prod.

## 6. Timing and volume

- Typical processing time: about 6–10 minutes per recording, up to ~15 minutes
  for long or AAC recordings when several run at once, plus up to 1 minute to
  the callback (UAT, 30 Nov 2026: 1.6-min BM call 6 min; 7.1-min BCM and
  18.6-min RCM recordings 10 min each, three at once; 14-min AAC RCM call
  14 min alongside other scoring).
- `items[].result` / `score` follow each matrix exactly; `not_evaluable: true`
  with a `reason` (and no item marks) when a recording cannot be scored against
  its matrix — e.g. a "BCM PD" that is an interview rather than the BCM's own
  narration.
- Daily volume: to be confirmed by Prodigee. The sandbox account runs at most 10
  Lambda executions at once (AWS default for new accounts); the Prodigee prod
  account should raise this before go-live for volumes above a few hundred a day.

## 7. Trying the API by hand (Postman)

`docs/postman/pragati-uat.postman_collection.json` with the environment
`docs/postman/pragati-uat.postman_environment.json`. Fill in `api_key` (given
by phone) and `audio_bcm` / `audio_bm` / `audio_rcm` / `audio_aac` with https
download links to TEST recordings in Pragati's own storage (valid at least 15
minutes; set `type_*` to the file's content type if it is not mp3). Then run
folder 0, "Send recording" in folders 1–4, wait ~6–10 minutes, and "Get result"
(the Visualize tab shows the scorecard). In production nobody does this by
hand: Pragati's backend makes the same calls when an officer uploads a recording.

## 8. UAT testing before the Pragati webhook is live

`POST /v1/mock-callback` (UAT only) stands in for Pragati's webhook: it checks
the signature exactly as Pragati will (5-minute window, HMAC over
`"<timestamp>.<raw body>"`) and logs what it received. UAT callbacks point
there until `dev.prodigeefinance.com` is live.

## Operations (Bell Blaze)

- Deploy / update: `python deploy_pragati.py` (or `--code-only`). Terraform: `terraform/pragati.tf`.
- Secrets (Secrets Manager): `audio-pd/pragati/uat/api-key` (`{"api_key": …}`) and
  `audio-pd/pragati/uat/hmac-secret` (`{"hmac_secret": …}`) — set the HMAC value
  to the one Atanu gives by phone; never put either in email or chat.
- Switch callbacks to Pragati: set `CALLBACK_URL` on `audio-pd-pragati-dev`.
- Offline tests: `python tests/test_pragati.py`.
- Job state is on the DynamoDB record (`source = pragati`): `status`,
  `callback_status` (PENDING / RETRY / DELIVERED / REJECTED / GAVE_UP),
  `callback_attempts`, `callback_http`, `audio_deleted_at`.
