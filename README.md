# Snapshot publisher

This repository validates and publishes versioned JSON snapshot trees. The default state is disabled. The synthetic smoke workflow uses no credentials. Test locally with Python 3.12 and Git.

```sh
python -B -m unittest discover -s scripts -p test_publish.py
python -I -B scripts/synthetic_runner.py --target all
```

## Deployment

1. Prepare a separate private destination with a README on main and no data branches. Keep its Actions disabled. Exclude forks, PR code and unreviewed changes from the publication environment. Restrict the environment to the main branch only, protect main, and keep debug logging off.
2. Set environment secrets in publication. SOURCE_READ must be a fine-grained Contents read token for the source alone. DATA_WRITE must be a separate Contents read/write token for the destination alone. Give neither token Actions, workflow editing or administration rights. Check these grants at issuance. The publisher checks visibility, not the full scope of a token. APPROVED_SHA is the exact reviewed source main SHA with the local staging adapter installed. Each change to main requires approval of the new SHA. For collection add KIS_APP_KEY and KIS_APP_SECRET. Never put these secrets in web settings.
3. Leave repository variable PUBLICATION_SCHEDULE unset. Pause competing publishers. Set repository variable PUBLICATION_MODE to initialize and dispatch initialize.yml on main once. It copies two allowlisted trees with no source history, using an atomic push with create-only leases. Compare both remote trees to the originals. Never delete existing data branches to retry.
4. Set PUBLICATION_MODE to live. Run board.yml, then market-heatmap.yml for each market. Check remote branch heads, trading dates, valuation and chart coverage privately. Enable the web deployment only after owner and read-only access have been verified. The browser needs source and data read access, and the operator needs Actions dispatch rights on this project.
5. PUBLICATION_SCHEDULE=enabled opts into the UTC schedules. Leave it off if using other scheduled collectors. There is no background scheduler in the browser. Do not run old and new writers in parallel. These fixed schedules do not adjust for US daylight saving time.
6. To stop, clear both variables, cancel outstanding runs and revoke deployment credentials. Reconcile the newest validated trees before routing clients back to the original store.

Private application code is checked out only on the ephemeral runner. The subprocess receives the vendor key pair, without GitHub tokens in its environment. The supervisor and child share an OS user, so this is not a sandbox for untrusted code. Outputs are checked before pushing with a lease. No private logs, artifacts or caches are uploaded. Workflow names, targets, timing and conclusion are public. Do not enable until project usage, permissions and resource limits are reviewed.


## Single-request publication

An owner dispatch of `board.yml` on `main` with `{"target":"refresh"}` runs the existing board (quotes **and** valuation history), KR and US collectors, sequentially inside one isolated job. No input keeps the existing board-only behavior; schedules, activation flags and the dedicated heatmap workflow are unchanged. Full refresh uses one reviewed checkout, one dependency install and the private manual collector's per-checkout encrypted vendor-token cache; nothing is uploaded as a cache or artifact.

Each data unit is validated separately against the latest private destination, then published with a branch lease. Board and its valuation history still commit together. A blocked unit retains its previous valid snapshot; siblings can still advance. An unchanged closed-market heatmap does not count as a new observation. The public log contains the fixed target and status only (`published`, `unchanged`, `blocked`), never raw collector output; an incomplete run exits unsuccessfully. Consumers should read the private destination receipts rather than treating a successful workflow or its finish time as a new quote.
