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

## The panel comment

`comment: true` on a repository (`repos: {owner/name: {comment: true}}`) makes the service keep one comment on each open
pull request with the same panel as the `CI Autopilot` check. It needs the app's `issues: write` permission. The comment
starts with a hidden marker; the service finds it by that marker and its own login, writes it once and changes it in
place (an edit notifies no one), and never touches anyone else's comment. Off by default: the panel is then only in the
check. The service still cannot approve or merge: `issues: write` allows neither, and the allowlist in `writer.py`
lists only creating the comment and changing it.
