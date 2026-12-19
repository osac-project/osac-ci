# The Autopilot service on ECS Fargate

`autopilot-ecs.yml` is one CloudFormation stack: an ECS cluster and a Fargate service (one task, 0.25 vCPU, 0.5 GB), an
Application Load Balancer with a certificate from ACM, a Route53 name, and a log group. The load balancer forwards only
`/webhook`; `/healthz` and `/metrics` are not reachable from the internet. ECS replaces a task whose health check fails
(`/healthz` answers 503 when a look has gone on, or a pull request has waited for one, longer than `stuck_seconds`).

The image is the same as on a host (`deploy/autopilot/Containerfile`); its `ecs-entrypoint.sh` writes the configuration and
the two secrets from the environment into the task's scratch directory and removes them from the environment before the
service starts. The task runs as a non-root user with a read-only root filesystem.

## Before the stack

```sh
REGION=us-east-1
# the two secrets: by file, so that no value is typed or printed
aws secretsmanager create-secret --region $REGION --name osac-ci/autopilot/app-key --secret-string file://app-key.pem
aws secretsmanager create-secret --region $REGION --name osac-ci/autopilot/webhook-secret --secret-string file://webhook-secret
# the image
aws ecr create-repository --region $REGION --repository-name osac-ci-autopilot --image-tag-mutability IMMUTABLE
podman build -t "$REGISTRY/osac-ci-autopilot:$SHA" -f deploy/autopilot/Containerfile .
aws ecr get-login-password --region $REGION | podman login --username AWS --password-stdin "$REGISTRY"
podman push "$REGISTRY/osac-ci-autopilot:$SHA"
```

## The stack

```sh
aws cloudformation deploy --region $REGION --stack-name autopilot --template-file deploy/autopilot/aws/autopilot-ecs.yml \
  --capabilities CAPABILITY_IAM --parameter-overrides ImageUri=... DomainName=... HostedZoneId=... VpcId=... \
  SubnetIds=subnet-a,subnet-b AppKeySecretArn=... WebhookSecretArn=... ServiceConfig="$(cat config.yml)"
```

The configuration file names the secrets as `/tmp/autopilot/app-key.pem` and `/tmp/autopilot/webhook-secret`; put the
history under `/data/history`, the retained file system the task mounts (under `/tmp` it is lost when the task is replaced).

**Commands in comments** (optional, per repository: `commands: true`): an organization member writes `@ci-autopilot
<command>` at the start of a line of a comment on a pull request and the service answers in a comment. `help` lists them;
`status` (or `why`) is the gate of the pull request now; `flake [job]` judges the failed jobs from the history of the same
job on other pull requests; `retest [job]` runs the failed jobs of the CI run again (twice for each commit, never in a
repository that is `dry_run`, never the E2E suites). `@autopilot` is not the handle: it is another person's account on
GitHub. Only `OWNER` and `MEMBER` are answered; a stranger, a bot and the service's own comments get nothing. The comment is
read again from GitHub when the command is carried out, nothing in it is run, each comment is answered once (also after a
restart: the service looks for its own reply on the pull request) and a pull request gets at most six answers in ten
minutes. The command is the whole first word (`retest2` is not `retest`). A command that fails is tried again twice, 30 and
60 seconds later; a re-run that was asked for is never asked twice, only a reply that GitHub refused is posted again, and a
re-run that GitHub refused for every job does not count against the commit. A person's token (a local trial) does not
answer commands. The log has `command`, `command-ignored` and `command-error`;
`autopilot_commands_total{command,result}` counts them. It needs the `issues: write` and `actions: write` the app has.

**Tokens limited to what the service uses** (optional, recommended): by default a token of the service carries
everything the app holds on every repository it is installed on, and only the allowlist of the writer limits what the
service does with it. `app.token_permissions` (a map of permission to `read` or `write`; a write is only accepted for
`actions`, `checks`, `issues`, `pull_requests` and `statuses`; the service needs `pull_requests: write` for the panel comment
and the answers to commands, because GitHub asks for it for a comment on a pull request) and `app.token_for_one_repository: true` ask GitHub for a
token with exactly those permissions for the one repository it is for, so granting the app more later (a `contents:
write` someone adds for another use) does not reach this service. An installation that does not hold a named permission
refuses the token (the log has the error), so the first deploy with it is watched; to go back, remove the two keys.

**Slack message for a failed merge queue entry** (optional): put the incoming webhook address in a Secrets Manager secret,
pass its ARN as `SlackWebhookSecretArn=...` and add `notify: {slack_webhook_file: /tmp/autopilot/slack-webhook, repos:
[...]}` to the configuration. The task then gets the address at start, as a file, like the other secrets. Without the
parameter nothing is sent; the failures are still counted (`autopilot_queue_failures_total` by repository and kind of job:
unit, integration, e2e, other), logged (`queue-failure`, with the pull request and each failed job and step) and recorded
in the history. A merge conflict or a removal is not a failure and tells nothing.

The channel is kept quiet in two ways. Only the tests are sent by default (`notify.kinds`: unit, integration, e2e and a
failure that names no job; add `other` to send lint and build failures too): all failures are still counted
(`autopilot_queue_failures_total`), logged and recorded. And when the same job fails on `group_after` (3) different pull
requests within `group_minutes` (30), one message says so ("the same failure on 3 entries: main or the infrastructure,
not the pull requests") and the failures of that job that follow are not sent until it has stopped for that long (the
log has `queue-failure-cascade` and `queue-failure-grouped`; `autopilot_slack_messages_total` counts `filtered` and
`grouped` next to `sent` and `failed`).

**Asking chai-bot to look at a failure** (optional, on top of the Slack message): a webhook cannot thread a reply, so this
takes a Slack app's bot token. Put a JSON secret in Secrets Manager with the keys `token` (xoxb-..., scope `chat:write`, the
bot must be in the channel), `channel_id` (the channel's id, not its name) and `chai_user_id` (chai-bot's Slack member id,
for a real mention), pass its ARN as `SlackBotSecretArn=...` and add `bot: {token_file: /tmp/autopilot/slack-bot-token,
channel_id_file: /tmp/autopilot/slack-channel-id, chai_user_id_file: /tmp/autopilot/chai-user-id}` to the `notify` section.
The message is then posted with the bot (the webhook stays the way back if Slack refuses it) and one reply under it asks
chai-bot to check the reason: whether it is known, whether it only comes from other pull requests or from main (then the
`:ignore:` reaction on the alert) or is a real failure (a ticket, the cause, a quarantine suggestion). It is one request
for each message, so a group of failures is one. The text is `ASK` in `notify.py`. A reply that fails is counted
(`autopilot_chai_pings_total` by `sent` and `failed`) and logged (`chai-ping`, `chai-ping-error`) and stops nothing.
Without the parameter and the key nothing changes.

One task (`DesiredCount` 0 or 1): two would both act on every pull request. Two tasks need a leader lease, which is not
built yet; until then a failed task is replaced in about a minute.

Delete the stack to remove everything but the secrets, the image, the history file system and the log group (it is retained: delete it by hand before creating a stack of the same name again).

## Cost

The service reads its own tagged cost from Cost Explorer through its task role (`cost:` in its configuration, the
permission `ce:GetCostAndUsage` in the template) and the dashboard shows it; what follows is the estimate it started
from. About $51 a month (an estimate from list prices): the Fargate task $18, the load balancer $16.4, three public IPv4
addresses $11, GitHub traffic out about $2, the rest (metrics, alarms, secrets, logs, ECR) about $3.5. S3 is not used.
The service is tagged `Name=<stack name>` (a cost allocation tag that is active in the account) and
`Project=osac-ci-autopilot`, and its tasks inherit them (`PropagateTags: SERVICE`), because CloudFormation does not put
its system tags on an ECS service. Deploy with `--tags Project=osac-ci-autopilot` so the other resources carry the
project too. In Cost Explorer filter by tag `Name` = the stack name for the Fargate task; `Project` appears once the
billing account activates it as a cost allocation tag. Tags reach a task when it is launched, so they show from the
first deploy that replaces it.
