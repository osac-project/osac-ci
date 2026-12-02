"""Autopilot as a service: the OSAC CI app hears the events of a pull request as webhooks and acts through the API, so
no workflow run is needed to decide anything (proof of concept, rehearsal repository only).

The rules it keeps, so that it does not grow into a second Prow:

* GitHub decides: approval is a review, gating is required checks, merging is the merge queue. The service reports and
  starts work; it never merges, approves for a person, or holds a pull request with a label.
* Stateless: every event only marks a pull request to look at again (``work.Dirty``); ``reconcile`` then reads the whole
  state from GitHub and the repository's policy. A restart, a missed delivery or a duplicate one changes nothing, and
  the sweep (``Service.sweep``) looks at every open pull request again every few minutes.
* Small: the decisions are osac-ci's own pure functions; this package is only the glue (webhook, queue, tokens).

In this first step the service writes nothing: ``reconcile`` returns a plan of what it would do, and the server logs it.
"""
