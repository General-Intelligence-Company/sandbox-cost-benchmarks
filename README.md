# Sandbox cost benchmarks

Runs the same browser task on Boat, Tensorlake, Beam, Modal, Blaxel, exe.dev and Vercel, and measures what it costs to pause the sandbox between tasks versus leaving it running. Costs come from two sources: CPU and memory samples taken inside the sandbox, and the provider's own billing records.

## Quick start

You need macOS or Linux and Python 3.11–3.13.

```sh
uv venv --python 3.13
source .venv/bin/activate
uv pip install -e '.[all]'
cp .env.example .env   # add keys for the providers you want to test
set -a; source .env; set +a

sandbox-cost check --providers vercel,modal
sandbox-cost run --providers vercel,modal --runs 10
sandbox-cost run --all --runs 10
```

`run` creates paid cloud resources. To try your setup cheaply first:

```sh
sandbox-cost run --providers tensorlake,boat --runs 1 --output results/setup-check
```

Provider names are `boat`, `tensorlake`, `beam`, `modal`, `blaxel`, `exe` and `vercel`.

## How a run works

One run is two tasks with a gap between them: task → wait 60 seconds → task. Each provider runs two variants side by side: one pauses the sandbox during the gap, the other leaves it running. `--runs 10` runs that sequence 10 times for each variant: 10 paused runs and 10 keep-running runs, with 20 completed tasks per variant.

All selected providers run at the same time. Modal runs its reserved and burst configurations separately; pass `--modal-mode reserved` or `--modal-mode burst` to run only one.

| Flag | Default | Allowed |
| --- | --- | --- |
| `--runs` | 10 | 1–10 |
| `--idle-seconds` | 60 | 1–3600 |
| `--output` | `results/<timestamp>` | must not exist yet |
| `--billing-wait-seconds` | 120 | 0–3600 (Vercel only) |

`check` only looks at local credentials and installed packages. It does not call any provider, so it cannot catch an expired token or a quota limit.

If any selected provider is missing credentials, `run` stops before creating anything and lists everything that is missing. If a provider fails partway through, its remaining runs are skipped and the other providers carry on. Failed attempts are kept, not retried.

## Credentials

| Provider | Environment variables | For billing data |
| --- | --- | --- |
| Boat | `BOAT_API_KEY`, `BOAT_ORG` | Usage is read from the stopped sandbox before it is deleted. |
| Tensorlake | `TENSORLAKE_API_KEY` | Install the [`tl` CLI](https://github.com/tensorlakeai/tensorlake#cli-installation) with `curl -fsSL https://tensorlake.ai/install \| sh`. |
| Beam | `BEAM_API_KEY` | Download the usage CSV from the dashboard after the run. |
| Modal | `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | The token must be allowed to run `modal billing report`. |
| Blaxel | `BL_API_KEY`, `BL_WORKSPACE`, `BL_ACCOUNT_ID` | The key needs billing metrics access. Get the account ID from the Blaxel accounts API. |
| exe.dev | `EXE_API_KEY` | The token must allow lifecycle commands and `team usage --json`. |
| Vercel | `VERCEL_TOKEN`, `VERCEL_TEAM_ID` | The token needs sandbox, project create/delete, and billing charges access. |

No AWS account is needed. The tool reads keys from the environment and never saves them. `.env` and `results/` are gitignored, and provider errors and billing records are redacted before they are saved.

## The task

Each sandbox starts from an image with a small React/Vite app, its dependencies, `agent-browser` and Chromium already installed. The harness builds the image before measurement starts and reuses it across runs.

1. Start the dev server and open the app at 1280 × 900.
2. Check the heading and color, submit the form, click the counter, and take a screenshot.
3. Edit the heading and color in the source, confirm the page updates, repeat the clicks, and take another screenshot.
4. Pause the sandbox, or leave the sandbox, browser and dev server running.
5. When the next task is due, resume if paused, check the previous edit is still there, and repeat with a new edit.
6. Save the screenshots, source diffs, logs, CPU and memory samples and billing records, then clean up.

The app's source is in `browser-fixture/`, and `context/browser-app.bundle` is the same app packaged for install inside the sandbox. The harness records the tool versions and file hashes it used.

The gap between tasks starts at the first task's last screenshot, so collecting results and pausing happen inside it rather than adding to it. That time, and the time spent resuming, is still billed. For Boat, billed time also includes waiting for the filesystem to be ready and the CPU used by file watching.

Beam pauses with a disk snapshot, Modal with a memory snapshot, and the others with their own pause or standby feature. Some of these keep the dev server in memory and some don't, so the task reuses the dev server if it is still running after a resume and starts it again if not.

## Default sizes

These are low-cost sizes that worked in our sizing tests. They are not necessarily the cheapest for your workload.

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

To change sizes or prices, copy `settings.example.toml` and pass it with `--config`. The default prices are what our accounts were charged in November 2026, not a live price list. Beam's charged rate differed from its published one, so check the rates against your own account. Size overrides for Modal apply only to reserved mode.

## Results

`run` prints a table and writes `results.md` and `results.json`. Each row is one provider configuration and variant, with completed tasks, estimated compute cost, provider-billed usage, usage after credits, and whether billing data is final. `results.json` adds the raw totals, rates and per-item billing records.

```text
cost per 1,000 tasks = total cost of every attempt / successful tasks × 1,000
```

Failed attempts still count toward cost. Building the image is recorded separately and left out of this number. The compute estimate uses each sandbox's measured lifetime and CPU and memory samples, and is a range because the samples miss some startup and shutdown time. It does not cover snapshot storage, network egress, subscriptions or tax, so provider-billed usage can be higher.

## Billing data

Some providers report usage late. To refresh it without rerunning anything:

```sh
sandbox-cost billing results/RUN
sandbox-cost billing results/RUN --beam-csv ~/Downloads/beam-usage.csv
sandbox-cost report results/RUN
```

| Provider | Billing data |
| --- | --- |
| Boat | Saved before each sandbox is deleted. |
| Tensorlake | The API returns estimates rounded to whole cents, so they are never marked final. The resource usage behind them is saved too. |
| Beam | Import the dashboard CSV. It needs `name`, `cost_usd` and `charged_usd` columns, and only this run's `vm/<id>` rows are used. |
| Modal, Blaxel | Marked provisional, because neither API says when a period's usage is final. |
| exe.dev | Collected once exe.dev's usage data covers the whole run. |
| Vercel | See below. |

Each Vercel variant runs in its own project so its charges can be told apart. Before tasks start, the tool waits up to `--billing-wait-seconds` for the image-build charges to appear, so it can subtract them later. If they don't appear in time, Vercel's task costs stay pending and only project totals are shown. Rerunning `billing` later cannot fix this, so raise the wait if Vercel's billing is slow for your account.

## Cleanup

Sandboxes and snapshots are deleted when a run ends, including when it fails. If a run is interrupted, clean up what it created:

```sh
sandbox-cost cleanup results/RUN
```

This deletes only resources recorded in that run's directory. Modal has no API to delete memory snapshots, so they stay until Modal expires them after seven days. Vercel projects are kept so billing can still be collected; once you have the final numbers, remove them:

```sh
sandbox-cost cleanup results/RUN --projects
```

Keep the run directory until cleanup and billing are done. `run.json` and the per-provider logs hold the resource IDs that cleanup needs.
