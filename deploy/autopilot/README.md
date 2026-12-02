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
