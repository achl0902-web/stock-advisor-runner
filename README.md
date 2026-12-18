# Snapshot publisher

This repository validates and publishes versioned JSON snapshot trees. The default state is disabled. The synthetic smoke workflow uses no credentials. Test locally with Python 3.12, Git and cryptography (the same dependency already locked by the private collector).

```sh
python -B -m unittest discover -s scripts
python -I -B scripts/synthetic_runner.py --target all
```

## Deployment

1. Prepare a separate private destination with a README on main and no data branches. Keep its Actions disabled. Exclude forks, PR code and unreviewed changes from the publication environment. Restrict the environment to the main branch only, protect main, and keep debug logging off.
2. Set environment secrets in publication. SOURCE_READ must be a fine-grained Contents read token for the source alone. DATA_WRITE must be a separate Contents read/write token for the destination alone. Give neither token Actions, workflow editing or administration rights. Check these grants at issuance. The publisher checks visibility, not the full scope of a token. APPROVED_SHA is the exact reviewed source main SHA with the local staging adapter installed. Each change to main requires approval of the new SHA. For collection add KIS_APP_KEY and KIS_APP_SECRET. Never put these secrets in web settings.
3. Leave repository variable PUBLICATION_SCHEDULE unset. Pause competing publishers. Set repository variable PUBLICATION_MODE to initialize and dispatch initialize.yml on main once. It copies two allowlisted trees with no source history, using an atomic push with create-only leases. Compare both remote trees to the originals. Never delete existing data branches to retry.
4. Complete the Durable authentication readiness gate below before setting PUBLICATION_MODE to live. Run board.yml, then market-heatmap.yml for each market. Check remote branch heads, trading dates, valuation and chart coverage privately. Enable the web deployment only after owner and read-only access have been verified. The browser needs source and data read access, and the operator needs Actions dispatch rights on this project.
5. PUBLICATION_SCHEDULE=enabled opts into the UTC schedules. Leave it off if using other scheduled collectors. There is no background scheduler in the browser. Do not run old and new writers in parallel. These fixed schedules do not adjust for US daylight saving time.
6. To stop, clear both variables, cancel outstanding runs and revoke deployment credentials. Reconcile the newest validated trees before routing clients back to the original store.

Private application code is checked out only on the ephemeral runner. The subprocess receives the vendor key pair, without GitHub tokens in its environment. The supervisor and child share an OS user, so this is not a sandbox for untrusted code. Outputs are checked before pushing with a lease. No private logs, artifacts or caches are uploaded. Workflow names, targets, timing and conclusion are public. Do not enable until project usage, permissions and resource limits are reviewed.


## Single-request publication

An owner dispatch of `board.yml` on `main` with `{"target":"refresh"}` runs the existing board (quotes **and** valuation history), KR and US collectors, sequentially inside one isolated job. No input keeps the existing board-only behavior; schedules, activation flags and the dedicated heatmap workflow are unchanged. Full refresh uses one reviewed checkout, one dependency install and the private manual collector's per-checkout encrypted vendor-token cache; nothing is uploaded as a cache or artifact.

Each data unit is validated separately against the latest private destination, then published with a branch lease. Board and its valuation history still commit together. A blocked unit retains its previous valid snapshot; siblings can still advance. An unchanged closed-market heatmap does not count as a new observation. The public log contains the fixed target and status only (`published`, `unchanged`, `blocked`), never raw collector output; an incomplete run exits unsuccessfully. Consumers should read the private destination receipts rather than treating a successful workflow or its finish time as a new quote.


## Durable authentication readiness gate

Before enabling any KIS publication, the approved private source must have the
cache-only KIS client (`EXTERNAL_TOKEN_ONLY = True`). Stop/disable every legacy
issuer and drain old jobs/checkouts with the app key, including any old
private Actions or Codespaces. A reviewed flag alone cannot disable older
copies already running. Leave publication disabled if this inventory is not
complete. Use only one coordinator for this key.

The coordinator uses `kis-auth-state/state.fernet` in the existing **private**
destination, separately from all board, heatmap and browser paths, with no
published artifacts or Actions caches. The state is authenticated/encrypted
under a domain-separated key derived from the existing server-side KIS
secret. A repository reader could fetch ciphertext if it explicitly requests
the auth branch; the Web does not request it and has no decryption key. No
new browser permission, KIS app key or user-entered token is needed.

On migration, confirm the latest actual issuance or ambiguous attempt and
drain every legacy issuer. In the existing protected environment, approve
the current cache-only private source's exact main SHA. Leave schedules off
and set `PUBLICATION_MODE=kis-bootstrap` only for initialization. Manually
dispatch **Initialize KIS state** from main as the repository owner. Choose `baseline` for a no-call initialization and supply
only the latest verified attempt in KST using
`YYYY-MM-DDTHH:MM:SS+09:00`; workflow inputs are not a place for secrets.
When using this migration's 2026-12-18 incident floor, use 11:48:00 KST or
later, whichever safely bounds all actual attempts. If verification is
ambiguous, leave the runner off.

In baseline mode the workflow reuses the existing secret environment and creates only the
encrypted `kis-auth-state` branch if absent. It never requests a provider
token, publishes market data, overwrites an existing state, or enables live
mode. Clear the variable after verified completion. A separate live
authorization is required. Earliest new issuance in this rollout is
2026-12-19 11:50 KST, or later if a more recent attempt or provider expiry
requires it. A verified existing cache can still be prepared offline using
`kis_state.make_import(last_verified_attempt, ciphertext, key, secret)`;
never replace an existing auth branch or reseed a blocked reservation.

A separately selected `recover` mode is available solely for the one
explicitly authorized 2026-12-18 recovery. The official [KIS sample](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/kis_auth.py)
documents reuse of an existing token on a request within six hours and an
alert on each request. Before 17:23 KST on that date, a confirmed create-only
encrypted reservation permits one KIS request, never a retry. It stores the
authenticated response immediately; timeout, refusal, invalid response or
save ambiguity leaves issuance blocked. An existing auth branch prevents
recovery. This exception does not shorten normal issuance, which still
waits at least 24 hours plus the margin from the recovery attempt, as
well as actual provider expiry. No browser, schedule or ordinary refresh
can use this path. After the deadline remove the disabled recovery choice
during maintenance; never reset the auth branch.

Where available, protect the auth branch against force push/delete to prevent
replaying earlier state. Normal coordinator updates are fast-forward with a
lease; keep the dedicated writer limited to this destination and never
restore older auth history manually.

An independently valid cached token is reused if at least 30 minutes remain
(enough time to finish a bundled collection). Inside that interval the job
can wait; this is not permission to issue before actual expiry. A new issuance is eligible
only after both verified expiry and 24 hours since the last request, with
a two-minute margin. Exactly one process can save and confirm an atomic CAS
reservation before the provider POST. No timeout, failure, missing cache,
uncertain POST or failed save opens an alternate issuance path. An unfinished
reservation remains blocked for verified maintenance; no timed retry against
an ambiguous provider event. If prerequisites are absent, keep the last valid
data. Synthetic tests alone do not establish production safety.
