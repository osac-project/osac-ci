#!/bin/sh
# The entrypoint of the Autopilot image on ECS (Fargate): the configuration and the secrets come in the environment
# (ECS reads the secrets from Secrets Manager into it), the service reads files. They are written to a private directory
# on the task's tmpfs and removed from the environment before the service starts, so nothing else in the container sees
# them. On a host the image runs with the config and secrets mounted as files instead, and this script is not used.
set -eu
umask 077
dir=/tmp/autopilot
mkdir -p "${dir}"
printf '%s' "${AUTOPILOT_APP_KEY:?the app's private key}" > "${dir}/app-key.pem"
printf '%s' "${AUTOPILOT_WEBHOOK_SECRET:?the webhook secret}" > "${dir}/webhook-secret"
printf '%s' "${AUTOPILOT_CONFIG:?the service configuration (YAML)}" > "${dir}/config.yml"
# Optional: the Slack webhook address for the message about a failed merge queue entry (the `notify` section of the config).
if [ -n "${AUTOPILOT_SLACK_WEBHOOK:-}" ]; then
  printf '%s' "${AUTOPILOT_SLACK_WEBHOOK}" > "${dir}/slack-webhook"
fi
# Optional: a Slack bot token, the channel id and chai-bot's member id, so that the message is threaded and chai-bot is
# asked to look at the failure (`notify.bot` of the config).
if [ -n "${AUTOPILOT_SLACK_BOT_TOKEN:-}" ]; then
  printf '%s' "${AUTOPILOT_SLACK_BOT_TOKEN}" > "${dir}/slack-bot-token"
  printf '%s' "${AUTOPILOT_SLACK_CHANNEL_ID:?the channel id of the bot}" > "${dir}/slack-channel-id"
  printf '%s' "${AUTOPILOT_CHAI_USER_ID:?the member id of chai-bot}" > "${dir}/chai-user-id"
fi
unset AUTOPILOT_APP_KEY AUTOPILOT_WEBHOOK_SECRET AUTOPILOT_CONFIG AUTOPILOT_SLACK_WEBHOOK
unset AUTOPILOT_SLACK_BOT_TOKEN AUTOPILOT_SLACK_CHANNEL_ID AUTOPILOT_CHAI_USER_ID
exec osac-ci serve --config "${dir}/config.yml"
