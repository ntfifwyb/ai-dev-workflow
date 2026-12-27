"""autopilotlib: the parts of bin/autopilot (its docstring says what autopilot does), each
readable and changeable alone. Not a command. Each part imports only those above it:

  common    the state files, settings and small helpers; bin/handoff and bin/jobs.py, loaded once
  pacing    plan pacing: when a window is used up, the day's share of the week
  sessions  reading a session's stream, and what its outcome means for the repo
  schedule  which picked repo works next
  recovery  the heartbeat, the run's lock, a crashed run and its leftover worktrees
  notify    the summary, the digest email, Telegram
  service   the systemd unit, a run in the background
  screen    the live screen and the picker
  runner    the run itself (class Run)
"""
