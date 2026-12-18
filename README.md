# stock-advisor-runner

Public runner for the private stock-advisor project. It collects market data with the private
code and publishes it to the private `stock-advisor-data` repository, which the web reads.
Public repositories get GitHub-hosted runner minutes for free, so the private repository's
quota is not used.

```
web ── dispatch publish.yml (target=refresh) ──▶ stock-advisor-runner (public, this repo)
 │                                                 │ read main (SOURCE_READ)      stock-advisor (private, read-only)
 │                                                 │ push data (DATA_WRITE)  ──▶  stock-advisor-data (private)
 └──────────────── read board-data / market-heatmap ◀──────────────────────────────┘
```

## What runs

`.github/workflows/publish.yml`, one job at a time (`concurrency: publish`), and `.github/workflows/kis-token.yml`.

| target | units | when |
| --- | --- | --- |
| `refresh` | board, kr, us | web "새로 불러오기"; 15:45 KST and after the US close |
| `board` / `kr` / `us` | that unit | manual |
| `universe` | index membership | 07:30 KST, Sun–Thu UTC |
| `token` | none (shared KIS token only) | `kis-token.yml`, every 30 minutes (:07, :37) |

`kis-token.yml` runs `publish.py token` in its own concurrency group. It fetches only the latest
`stock-advisor` commit (for the hash-pinned lock file) and renews the shared token once its
window opens, so private watchers reading `kis-auth-state` are without a valid token for at most
about 30 minutes instead of until the next publish run. Most runs print `kis: ready` and write
nothing. A run that hits an error during renewal fails (`kis: blocked`); a closed window is `kis: waiting`.

`scripts/publish.py`:

1. Checks that `stock-advisor` and `stock-advisor-data` are private, checks out the current
   `stock-advisor` main (full history; the valuation history replays account changes) and
   installs `.github/board.lock` with hashes.
2. Gets the shared KIS token from the encrypted `kis-auth-state` branch (`scripts/kis_state.py`).
   KIS allows one token a day: a new one is requested only after the current one expires and
   24 hours after the last request, by the single run whose reservation wins the branch lease.
   While the window is closed the log shows `kis: waiting` and collectors fall back or report.
3. For each unit, runs `python -m tools.manual <unit> --publish` from the private code. The
   child gets the KIS key pair but no GitHub token and writes into a local bare repository.
4. Validates the result (file allowlist, newer timestamps, board quality, heatmap touches only
   its own file) and pushes it as a single history-less commit with `--force-with-lease`.
   A failed unit keeps the previous data; the other units still publish.

The public log shows only `unit: published | unchanged | blocked (reason)`. The reason is the
fixed text that `tools.manual` prints after `보류:`; collector output is never printed.

## Settings

Environment `publication` (deployment branch: main):

- `SOURCE_READ`: fine-grained token, `stock-advisor` only, Contents read.
- `DATA_WRITE`: fine-grained token, `stock-advisor-data` only, Contents read and write.
- `KIS_APP_KEY`, `KIS_APP_SECRET`.

To stop collection, disable the workflow in the Actions tab. To stop token renewal, disable `kis-token`.
