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

`.github/workflows/publish.yml`, one job at a time (`concurrency: publish`), `.github/workflows/kis-token.yml`, `.github/workflows/calendar.yml` and `.github/workflows/disclosures.yml` (both below).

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

The broker drops all traffic from some GitHub runner addresses for the whole life of the runner (15 of 100
runners on 2027-01-02: 11 of 12 on AWS, 4 of 88 on Azure). `publish.yml` therefore first opens one connection to the
broker; a runner that cannot hands over to a new one, which adds about 10 seconds. The third runner runs regardless,
because the board can still use Yahoo.

`scripts/publish.py`:

1. Checks that `stock-advisor` and `stock-advisor-data` are private, checks out the current
   `stock-advisor` main (full history; the valuation history replays account changes) and
   installs `.github/board.lock` with hashes (in parallel with the checkout; reinstalled if the
   checked-out lock differs). The installer is `uv`, itself pinned by hash in `scripts/uv-tool.lock`.
2. Gets the shared KIS token from the encrypted `kis-auth-state` branch (`scripts/kis_state.py`).
   KIS allows one token a day: a new one is requested only after the current one expires and
   24 hours after the last request, by the single run whose reservation wins the branch lease.
   While the window is closed the log shows `kis: waiting` and collectors fall back or report.
3. Runs `python -m tools.manual <unit> --publish` from the private code for all units at the same
   time, each in its own checkout. The child gets the KIS key pair but no GitHub token and writes
   into a local bare repository. The children share one KIS call schedule (`KIS_PACE_FILE`, 18 calls
   a second in total; the limit of 20 is per app key). A board attempt normally takes 15-25 s; it is
   killed after 45 s and started once more, so a data source that stops answering cannot hold it.
4. Validates the result (file allowlist, newer timestamps, board quality, heatmap touches only
   its own file) and pushes it as a single history-less commit with `--force-with-lease`. `kr` and
   `us` share a branch: the second one puts its file on top of what the first one published.
   A failed unit keeps the previous data; the other units still publish.

The public log shows only `setup: done`, `unit: published | unchanged | blocked (reason)` and the seconds each took. The
reason is the fixed text that `tools.manual` prints after `보류:`, or `timeout at <stage>` with the last
stage name printed after `단계:`; collector output is never printed.

## Market calendar

`.github/workflows/calendar.yml` (`concurrency: calendar`, 06:42 and 18:42 KST) runs
`scripts/market_calendar.py`, which publishes the `market-calendar` branch of `stock-advisor-data`:

1. Reads `calendar.pin`, the reviewed `stock-advisor` commit to run. It must be on `main`
   (otherwise `calendar: blocked (pin not on main)`). Changing the pin is a reviewed change to
   this repository; daily data needs none.
2. Fetches `main` and the `event-candidates` branch once. Code comes from the pin; data files
   (`config/*.json`, `reports/disclosure_state.json`, `etfwatch/data/*`) from that `main` commit;
   candidates from `candidates.json` on that `event-candidates` commit, with its commit time
   (stale after 48 hours). Later pushes to either branch do not affect the run.
3. Installs `.github/events.lock` with hashes and runs `python -m advisor.events` with the
   previous `events.json` (on the first run, `reports/events.json` of the snapshot). The child
   gets `DART_API_KEY` and `FRED_API_KEY` only, no GitHub token, and its output is discarded.
4. Publishes `events.json`, `audit.json` (candidate checks), `candidates.json` (the bytes used)
   and `manifest.json` (`approved_source_sha`, `data_sha`, `candidate_sha`,
   `candidate_committed_at`, `previous_commit`, `published_at`, file digests) as one commit whose
   parent is the branch head read at the start. The push has no force, so a concurrent update
   makes it fail (`push refused`) instead of overwriting; history is kept.

A failing source does not block publication: `events.json` records it under `sources` (`stale`
keeps earlier rows and `last_ok_at`, `unavailable` means no earlier data). A collector failure,
invalid output, a missing lock or a refused push publishes nothing and fails the run; the web
warns when `manifest.json` is older than 36 hours.

## Disclosures

`.github/workflows/disclosures.yml` (`concurrency: disclosures`, weekdays 08:20, 12:20, 16:20 and 18:50 KST) runs
`scripts/disclosures.py`, which looks for new DART filings and publishes the `disclosure-watch` branch of
`stock-advisor-data`:

1. The only personal data this job receives is **stock codes**. It makes a blobless, sparse fetch of `stock-advisor`
   main: the `advisor/` code, `.github/events.lock`, `config/etf.json` and `config/disclosure_targets.json`. Account,
   order and plan files are never downloaded. If the target file holds anything but six-character codes the run stops
   (`blocked (targets are not plain codes)`).
2. Reads the previous state from the branch. Without one it stops (`blocked (no earlier state)`): starting empty would
   mark everything already filed as seen.
3. Installs `.github/events.lock` with hashes and runs `python -m advisor.disclosurewatch <folder>`. The child gets
   `DART_API_KEY`, the KIS key pair and the shared KIS token (read only), no GitHub token. Its output is discarded.
4. Publishes `disclosure_state.json`, `etf_watch.json` and a readable `README.md` as one commit on top of the head it
   read, without force. A result that lost earlier filings is refused.

The log shows only `disclosures: published`, `published (some lookups failed)` or `blocked (reason)`. The last two fail
the run; failed lookups are retried by the next run, back to the last successful check. Keyword filtering, accounts and
"handled" marks stay in `stock-advisor`.

## Settings

Environment `publication` (deployment branch: main):

- `SOURCE_READ`: fine-grained token, `stock-advisor` only, Contents read.
- `DATA_WRITE`: fine-grained token, `stock-advisor-data` only, Contents read and write.
- `KIS_APP_KEY`, `KIS_APP_SECRET`.
- `DART_API_KEY`: used by `calendar.yml` and `disclosures.yml`.
- `FRED_API_KEY`: used by `calendar.yml` for the US jobless claims and ADP release dates. Without it those two sources are marked unavailable.

To stop collection, disable the workflow in the Actions tab. To stop token renewal, disable `kis-token`. To stop the calendar, disable `calendar`. To stop the disclosure check, disable `disclosures`.
