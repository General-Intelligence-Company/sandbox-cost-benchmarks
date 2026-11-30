# Sandbox cost benchmarks

Run the same browser task on **Boat, Tensorlake, Beam, Modal, Blaxel, exe.dev and Vercel**. Compare pausing between tasks with leaving the sandbox running, using both guest telemetry and provider-recorded costs.

## Run it

Requires macOS or Linux and Python 3.11–3.13. Provider SDKs are pinned to the versions used by this harness.

```sh
uv venv --python 3.13
source .venv/bin/activate
uv pip install -e '.[all]'
cp .env.example .env
# Fill in the credentials for the providers you want to test.
set -a; source .env; set +a

sandbox-cost check --providers vercel,modal
sandbox-cost run --providers vercel,modal --pairs 10
# Or run every provider:
sandbox-cost run --all --pairs 10
```

Every selected provider starts concurrently. Each provider runs its pause and stay-running arms concurrently, with one matched pair at a time. Modal runs reserved and burst configurations separately by default. Use `--modal-mode reserved` or `--modal-mode burst` to select one.

**If any selected provider is missing credentials, the entire command exits before creating anything.** Missing credentials are listed together. `check` makes no provider calls; it checks local configuration and dependencies, not account quota or token validity. A provider failure during `run` preserves that attempt, stops further pairs for that provider, and lets the other providers finish. There are no replacement attempts.

For a small setup check:

```sh
sandbox-cost run --providers tensorlake,boat --pairs 1 --output results/setup-check
```

Runs create paid cloud resources. Default: 10 matched pairs per configuration, 60 seconds between tasks. Each arm completes two tasks per pair: 20 tasks for pause and 20 for stay running. You can set `--pairs 1` through `10`, and `--idle-seconds 60`. Output directories must be new so previous evidence is never overwritten.

## Credentials

| Provider | Required environment variables | Billing access |
| --- | --- | --- |
| Boat | `BOAT_API_KEY`, `BOAT_ORG` | Stopped-sandbox usage API, captured before deletion |
| Tensorlake | `TENSORLAKE_API_KEY` | Install the official `tl` CLI; usage API currently returns whole-cent estimates |
| Beam | `BEAM_API_KEY` | Import the dashboard's usage CSV after the run |
| Modal | `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | Token must permit `modal billing report`; isolated apps per strategy |
| Blaxel | `BL_API_KEY`, `BL_WORKSPACE`, `BL_ACCOUNT_ID` | Account billing metrics permission; account ID from the Blaxel accounts API |
| exe.dev | `EXE_API_KEY` | API token permitting lifecycle commands and `team usage --json` |
| Vercel | `VERCEL_TOKEN`, `VERCEL_TEAM_ID` | Sandbox, project creation/deletion and billing charges permissions |

No AWS credentials or S3 bucket are needed. Credentials stay in the environment. Results and `.env` are ignored by Git; provider errors and receipts are redacted before writing.

For Tensorlake, install its standalone CLI using the [official instructions](https://github.com/tensorlakeai/tensorlake#cli-installation): `curl -fsSL https://tensorlake.ai/install | sh`. The usage command uses `TENSORLAKE_API_KEY` from the same environment as the SDK.

## What each sandbox does

1. Start from a prepared image with the example React/Vite repository, dependencies, `agent-browser` and Chromium installed.
2. Start the dev server and open the app at 1280 × 900.
3. Check its heading and color, submit the form, click the counter, and take a screenshot.
4. Change the source heading and color; observe the update, repeat the interactions, and take another screenshot.
5. Either pause/save the sandbox or keep it, the browser and the dev server running.
6. At the second task's scheduled arrival, restore if needed, confirm the previous edit survived, and repeat the task with a new edit.
7. Collect four screenshots per arm, source diffs, logs, CPU/RAM samples and provider receipts, then clean up.

Preparation runs outside measured tasks. Every run builds its own prepared image or snapshot. The fixture source is in `browser-fixture/`; `context/browser-app.bundle` is the same repository bundled for guest installation. Tool versions and hashes are recorded. The lifecycle and evidence code is reused from our sandbox benchmarks and browser-cost experiments.

The idle clock starts at the first task's final screenshot. Collection and pause time count against that interval. Lifecycle, restore and collection overhead remain in billable lifetime. Boat's filesystem readiness wait and file-watching CPU are included. Beam uses disk snapshots; Modal uses memory snapshots; the other providers use their native pause/standby path. A snapshot is not assumed to preserve RAM unless that path does.

## Default configurations

These are the working lower-cost configurations from our sizing tests, not a claim that they are the cheapest for every workload or account.

| Configuration | vCPU | RAM |
| --- | ---: | ---: |
| Boat small | 2 | 4 GiB |
| Tensorlake | 0.25 | 1 GiB |
| Beam Performance | 1 | 1 GiB |
| Modal reserved | 0.125 | 1 GiB |
| Modal burst | 0.125 request, 4 limit | 128 MiB request, 8 GiB limit |
| Blaxel | 0.25 | 512 MiB |
| exe.dev standalone | 1 | 2 GiB |
| Vercel | 1 | 2 GiB |

Use `--config settings.toml` to override size and tariffs. See `settings.example.toml`. Default tariffs are our recorded November 2026 account rates, not a live pricing feed. Beam's recorded rate differs from its advertised rate. Check them against your account before comparing estimates. Modal burst keeps its existing request/limit settings; the Modal size override applies to reserved mode.

## Results and billing

The command prints a table and writes `results.md` and `results.json`. Rows show each configuration and strategy, verified completed tasks, compute estimate per 1,000 tasks, provider usage per 1,000 tasks, and billing status. JSON also contains raw totals, after-credit amounts when available, coverage, rates and component receipts.

```text
cost per 1,000 tasks = all attributable attempted-case costs / verified completed tasks × 1,000
```

Failed attempts stay in the cost numerator. Preparation is recorded separately. Estimates use measured lifetimes and CPU/RAM samples, preserving an interval for unobserved startup/shutdown usage. Compute estimates exclude snapshot storage, egress, subscriptions and taxes; provider records can include additional metered items. Provider usage is not necessarily the amount paid after account-wide credits.

Refresh delayed billing without rerunning tests:

```sh
sandbox-cost billing results/RUN
sandbox-cost billing results/RUN --beam-csv ~/Downloads/beam-usage.csv
sandbox-cost report results/RUN
```

Beam CSV must contain `name`, `cost_usd` and `charged_usd`; only this run's `vm/<id>` rows are imported. Boat bills are saved before deletion. exe.dev waits for its usage rollup to cover the run. Modal and Blaxel API values are marked provisional because they provide no final settlement watermark. Tensorlake's whole-cent estimates and resource quantities are saved, but rounded zero is not presented as a precise billed cost.

Vercel uses a separate project per strategy. Before tasks start, the harness waits up to 120 seconds for a stable preparation-only bill. Set `--billing-wait-seconds 3600` to allow longer. Task charges are shown only when that baseline and expected creation coverage are present. If the export is delayed or credit allocation makes coverage unresolvable, the table stays pending and preserves the project totals. A later refresh cannot recreate a missing preparation-only baseline.

## Cleanup

Sandboxes and removable snapshots are cleaned in `finally` blocks, with absence checks. If interrupted, rerun cleanup against the exact campaign directory:

```sh
sandbox-cost cleanup results/RUN
```

This reconciles the run's recorded resources only; it never launches replacement work. Modal's memory snapshots currently have provider-managed expiry and remain listed in the ledger. Vercel's empty projects are retained for billing collection; remove them after collecting charges:

```sh
sandbox-cost cleanup results/RUN --projects
```

Preserve the output directory until cleanup and billing are complete. `run.json`, per-operation journals and per-provider artifacts contain the resource IDs needed for recovery.
