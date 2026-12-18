# Private Stock Advisor review bridge (draft)

This extension lets a connected AI submit a structured request through the existing
private data repository, and executes the current Stock Advisor CLI in the existing
runner. No AI API key or paid inference service is necessary. The AI performs the
research and independent analyst stages in its own conversation, and submits their
structured outputs for the existing CLI to validate and aggregate.

The runner needs its existing SOURCE_READ, DATA_WRITE and KIS key pair. It reads
the encrypted token state only, never issues tokens here. Optional DART_API_KEY,
FRED_API_KEY and FINNHUB_API_KEY may be provisioned in the publication environment
if required by the existing collector. Missing providers follow the existing
collector and gate. Do not move secret values into request files.

## Exchange protocol (both branches in stock-advisor-data)

- Generate a random lower-case 32-character hexadecimal job ID.
- Create review-request/<ID> with a tree containing only request.json (use GitHub
  Git Data API, an ordinary data commit; no public issue, PR or workflow input).
- Example initial request (adapt the intent to the actual user question):

```json
{"version":1,"step":"prepare","query":"SPY","market":"US","account":"main","intent":{"type":"정기 적립"}}
```

The runner checks the queue every five minutes (GitHub can delay scheduled runs).
Manual workflow_dispatch is also supported. Only one request is handled per
invocation. The existing market publish and token renewal workflows are unchanged.

Read review-result/<ID> at a pinned commit SHA. Its manifest.json identifies the
processed request SHA, source SHA, run ID, state, next stage, and file SHA-256
digests. Only adopt a result matching the submitted request SHA. The runner
authenticates previous results on resumption. All reads and writes remain in the
private data repository. Do not transfer inputs to public logs or artifacts.

- waiting / research: read run/input_research.md, follow the original research
  instructions and submit the JSON consumed by advisor.cli add-research.
- waiting / delta: read run/input_delta.md and submit the JSON consumed by add-delta.
- waiting / analysis: run independent analysts following each requested
  run/input_analysis_<slot>.md. Submit all requested slots, each containing the
  JSON consumed by advisor.cli validate. The CLI handles escalation and tiebreaks.
- complete: existing after-analysis --no-git and gitops.verify_publication
  succeeded. Read run/report.md and run/final_decision.json. Collection and
  gate success by themselves are not a complete review.
- failed: the manifest includes a fixed failing phase. No new official decision.
  Start a new ID if re-collection is necessary.

A follow-up replaces request.json on the same request branch using a normal
fast-forward commit. Example, with the exact prior result commit SHA:

```json
{"version":1,"step":"analysis","previous":"<40-character prior result commit SHA>","input":{"1":{},"2":{}}}
```

The empty objects are placeholders only. Submit actual independently derived
analysis documents and only the slots listed in the returned bundles. Research
and delta steps instead contain a single structured input object. If source main
changes during a review, the bridge currently requires a new prepare. This is
a conservative first implementation to preserve the same source and account state.

## Completing the existing official record

The connector can read the completed result, then construct a normal private
stock-advisor commit with the verified request and run files and the generated
price_alerts.json projection. It must first check the manifest's file digests
and the exact source main SHA against the current main. Only copy the request
to requests/<run-id>.json, the run files under runs/<run-id>/, and the generated
price_alerts.json to config/price_alerts.json. Do not copy raw provider output,
logs, authentication state, other account files or policy files. Require that
the run ID does not already exist. The commit must have that exact main SHA as
its parent and use a non-force ref update with expected head. If the head has
changed, re-prepare and revalidate. Do not report an official journal publication
until the remote commit is verified. The runner itself never writes source.

This publishing procedure is specified for the connecting AI, not yet an
automatically validated end-to-end integration. The existing private analyze
workflow may still be triggered by a published requests file; its operation is
outside this draft. Do not claim the old private Actions path has been restored.

## Verification status

Local fixture tests exercise request validation, Git mailbox roundtrip, original
bytes, conflict rejection, path validation, signed result integrity and stage
output parsing. No real provider was contacted. A draft PR does not activate the
schedule. Before production adoption, validate actual dependency install,
prepare -> research/delta -> independent analysis -> final report and source
publication with a user-approved reference review, check provider coverage and
confirm actual public runner logs contain no private request or result.
