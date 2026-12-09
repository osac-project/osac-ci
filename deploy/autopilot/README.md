# Autopilot service: proof of concept

The OSAC CI logic as one event-driven service (`osac-ci serve`, see `src/osac_ci/service/`), tried on
`osac-project/osac-ci-rehearsal` only, with its own GitHub App ("CI Autopilot"). Nothing here is used by osac.

## On the host (osac-ci-1)

- User `autopilot`: a system user without a login shell, lingering on, rootless podman with its own storage
  (`~/.config/containers/storage.conf`). Its files: `~/secrets/` (0700: `app-key.pem` and `webhook-secret`, 0400,
  put there by a person, never in an image or a log) and `~/service/` (the configuration and the build context).
- Build from a commit of osac-ci (as `autopilot`, in `~/service/src`): `podman build -t localhost/osac-autopilot:poc
  -f deploy/autopilot/Containerfile .`
- Run: `autopilot.container` in `~/.config/containers/systemd/`, then `systemctl --user daemon-reload` and
  `systemctl --user restart autopilot`. Logs: `journalctl --user -u autopilot` (one JSON object per line).
- Deliveries come through the smee channel of the configuration (an outgoing connection); the endpoint is also on
  `127.0.0.1:18086` for `/healthz`.

## Safety

The app is installed on the rehearsal repository only, and the service runs with `dry_run: true` until the steps that
write are reviewed. See the security section of the plan for what the service may and may not do.

## Scale

An app's installation token may make about 5,000 requests an hour, and the service is only as fast as that allows. On a
repository the size of osac (294 open pull requests, about 105 runs an hour) the first version would have asked for
about 49,000 an hour; with the settings below it asks for about 2,600 (`tests/unit/test_scale_simulation.py`, which
prints the table). What does it, all of it settings of the configuration:

- `sweep_seconds`: how often the open pull requests are listed (a few requests). A pull request is looked at again only
  when it changed since its last look, every `unsettled_seconds` while it has work in flight, and every
  `full_sweep_seconds` as a net for a missed delivery. After a start, what changed in the last day goes first and the
  rest is spread over the full sweep.
- `debounce_seconds` (people's events) and `job_debounce_seconds` (jobs): a burst of events is one look.
- `job_events`: `decisive` looks at a job that ends without success and at the end of a run, not at every job that
  succeeds; `completed` at every end; `all` at every event.
- Conditional reads (no setting): a read GitHub answers "not modified" costs nothing, so a look pays only for what
  changed.
- Queue entries (no setting): a commit is looked at as a merge queue entry when the delivery names a
  `gh-readonly-queue/` branch, or the queue sweep lists it. Workflows that run on the default branch report on its tip,
  which is no entry. Where a list of runs is behind, a commit's check runs are read newest first, an hour back, so that
  a tip with thousands of them is no error.
- `budget_reserve` and `budget_floor`: below the reserve only events and queue entries are looked at; below the floor
  nothing is, until GitHub gives the budget back (it names the time in every answer).

## History

`history: {path: /data/history}` records what the service saw and did, as one JSON line each, in
`<path>/<owner>__<repo>/<YYYY-MM>.jsonl` (the quadlet mounts `~/history` there). It is a record only: nothing reads it to
decide. GitHub keeps pull requests, reviews, comments and runs, so none of that is copied. What is recorded: each job that
ended (once: key = job id and attempt; with its duration and the first failed step), each change of the CI, E2E and gate
state of a pull request or merge queue entry with the reason, and each action the service took (a run started or
cancelled, a check written) with why. `jq` reads it; `osac-ci history --path DIR summary|show [--repo R] [--pr N]
[--since T]` summarises it. A failure to write it is logged (`history-error`) and never stops a look. Old months are
deleted at start (`keep_months`, 18). Expect about 5 MB a day on a repository the size of osac.

## Merges and force merges

A look at a pull request that is merged records one `merge` entry (events `merges`, on by default; once per pull request
and merge commit, also across restarts): who merged it (`by`), when (`at`), and a `verdict`: `queue` (the merge queue made it: a merge queue run of Actions ran on the merge commit; GitHub names the person who queued the pull request as `by`), `clean` (every check the base branch requires had passed on the head commit), `forced` (a person merged while a
required check was missing, failed or still running: `missing` names them) or `unknown` (the rules or checks could not be
read). A record judged by older rules is looked at again at start (`merges-rejudged`) and replaced. It reads only, so it also runs on a repository in `dry_run`, and it asks GitHub for the rules and the checks of
the head commit only for a merged pull request, once. `/metrics` has `autopilot_merges_recent{repo,verdict,window}`
(the merges of the last `24h` and `30d` by verdict, every repository and verdict there from the start at 0) and, for each
forced merge of the last 30 days, `autopilot_forced_merge_timestamp_seconds{repo,pr,by,missing}`, whose value is the time
it was merged. They are counted from the history, which the service reads back at start, so a restart loses nothing;
they are gauges on purpose (a counter that starts at 1 reads 0 in `increase()`). Not seen: an approval bypassed while
every check passed (a ruleset bypass in GitHub's rule insights; reading it needs the app to have read access to the
repository's administration).

## What is kept for the features not built yet

Before the service starts suites on a request, authorizes a commit, switches auto-merge on or guards the merge queue,
it keeps the facts those need (events `observations`, on by default; nothing is written to GitHub). Every delivery is
read, also the ones the service ignores, and each becomes one record in the history, once, also across restarts, and a
log line of the same kind:

- `request`: a `/test` comment (who, the suites, GitHub's `author_association`), the `/ok-to-test` comment of a person
  (bots' boilerplate is not kept), and a box ticked on the comment of a bot (the control comment): who and which suite.
- `pr-event`: `auto_merge_enabled`, `auto_merge_disabled`, `enqueued` and `dequeued` (with GitHub's reason), by whom, when.

Each `merge` record also carries what the gate, CI and E2E last said (`gate`, `ci`, `e2e`): about the head commit, or
for a merge the queue made (it was tested as a queue entry, on the merge commit) about that entry, with
`gate_of: entry`. The head commit never stands in for a queue entry. Where the service only watches (a dry run) it
starts no E2E, so the E2E of a queue entry is the `E2E` check the current flow wrote on that commit
(`e2e_of: current-flow`): what is compared then is the service's judgment of CI, not which suites it would have run.
`/metrics` has `autopilot_merges_by_gate{repo,verdict,gate,window="30d"}`: the evidence that the gate agrees with what
was merged (a `forced` merge with gate `failed` is a person overruling it; `unrecorded` is a merge the service has no
word on). `jq` reads them: `jq -c 'select(.kind=="request")' <path>/<owner>__<repo>/*.jsonl`.

A merge can be missed (a delivery that never came, or a look made before GitHub said the pull request was merged), so at
start and every ten minutes the pull requests closed last are listed (one request for each repository) and each merge of
the last two days with no record is looked at (log line `catch-up`).

## Memory

Most of it is the cache of GitHub's answers, kept so that a read GitHub answers with 304 costs nothing. They are kept as
compressed JSON, limited to 5,000 answers and 64 MB. `/metrics` has `autopilot_memory_bytes`, `autopilot_cache_entries`,
`autopilot_cache_bytes` and `autopilot_cache_limit_bytes`.

On ECS `/metrics` also says what the task has and uses (`autopilot_task_*`, from the task metadata endpoint, no
permission needed) and, with `ecs:DescribeServices` on its own service, how many tasks are wanted, running and starting
and how the rollout stands (`autopilot_service_*`, read once a minute). A failed read leaves those numbers out and is
logged once (`capacity-error`); it is no part of the health. The service runs one task: two need a leader lease.

## What the service costs

`cost: {tag_value: autopilot-trial, refresh_hours: 12}` makes the service read its own bill from AWS Cost Explorer with
the credentials of its task role (ECS gives them; for a trial, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`). It asks
for everything tagged `Name` or with the stack name equal to `tag_value`, day by day for the month so far, by AWS
service, and `/metrics` has `autopilot_cost_usd{service,kind,window}` (`kind` is `unblended`, the usage before a Savings
Plan's credit, or `amortized`, with the plan spread over the usage it covers; `window` is `month` so far or `yesterday`)
and `autopilot_cost_updated_timestamp_seconds` (0 until the first read). Neither figure is the invoice: a tag filter
sees only the lines that carry tags, and the plan's credit and the account's discounts (an enterprise and a private rate
card discount, about 10%) carry none. The Fargate task shows its full price as `unblended` although the plan covers it,
and `amortized` is the closest to what it costs, a little above it. Cost Explorer is about a day behind and each
read costs $0.01, hence the default of twice a day. A failed read
keeps the last numbers and is logged as `cost-error` (a missing permission shows as `AccessDeniedException`); it is no
part of the health of the service. The request is signed here with the standard library, no AWS SDK; the test has
signatures made by botocore for the same request. The task role needs `ce:GetCostAndUsage` (the CloudFormation template
has it).

## The panel comment

`comment: true` on a repository (`repos: {owner/name: {comment: true}}`) makes the service keep one comment on each open
pull request with the same panel as the `CI Autopilot` check. It needs the app's `issues: write` permission. The comment
starts with a hidden marker; the service finds it by that marker and its own login, writes it once and changes it in
place (an edit notifies no one), and never touches anyone else's comment. Off by default: the panel is then only in the
check. The service still cannot approve or merge: `issues: write` allows neither, and the allowlist in `writer.py`
lists only creating the comment and changing it.

## Flake verdicts

With `flakes:` in the repository's policy file (and `history:` in the service's configuration) a job that fails gets a
verdict under the panel, in the check and in the comment, and in the history as `flake:<job>`: **Likely a flake**,
**Infrastructure**, **Main may be broken**, **Likely this change** or **Unknown**, each with the signals behind it. A job
that failed and then passed on a re-run of the same commit is reported as a flake too. It is a guess from what the history
recorded about the same job on other pull requests in the window; it re-runs nothing and labels nothing (`act: report`).

```yaml
flakes:
  window_days: 7            # how far back the job's history is read (1 to 14)
  infra_steps: ["Build and load component images", "Install OSAC"]   # setup steps, not tests
  min_runs: 5               # fewer runs than this in the window: Unknown
  other_prs: 2              # other pull requests with the same failure that make a flake
  broken_prs: 3             # other pull requests failing it with none passing: main may be broken
  act: report
```

Not used yet: the failing test from the JUnit output, and the files of the change against what the job covers.

### The comment is made first

A comment cannot be moved, and bots such as CodeRabbit comment within seconds of a pull request opening. With
`comment: true` the service therefore makes its comment before it reads anything else about a pull request that was just
opened: a short "starting" placeholder, posted without looking for an existing comment (none can be there) and without
the wait other events have. The look that follows fills the same comment in. A pull request that was reopened, or taken
out of draft, has its comment looked for and kept as it is: a placeholder never replaces a panel.
