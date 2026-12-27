"""pacing: plan pacing: when a 5-hour or weekly window is used up, and the day's share of the week
(pure)."""

from .common import DAY, clock, env_num


# share of a plan window that counts as used up; a session running when the 5-hour window
# reaches it is paused (resumed after the reset), leaving the rest for the owner
THRESHOLD = min(1.0, max(0.05, env_num("AUTOPILOT_THRESHOLD", 0.90)))


MARGIN = 60        # seconds after a reset before going on


WEEK_PACE = bool(env_num("AUTOPILOT_WEEK_PACE", 1))   # pace the weekly window by days left


def used_up(window, now):
    """A window at the threshold (or refusing requests) that hasn't reset yet."""
    full = (window.get("utilization") or 0) >= THRESHOLD or window.get("status") == "rejected"
    return full and (window.get("resetsAt") or 0) > now


def pause_now(limits, now):
    """A running session must pause: the 5-hour window reached the threshold. The weekly one
    doesn't pause it (the session finishes first; the next one waits)."""
    return used_up(limits.get("five_hour") or {}, now)


def day_pace(base, resets_at, now):
    """Today's share of the weekly window: days count back from the reset (1 to 7, today
    included); today may go from base (the utilization when it began) to base plus what's left
    below the threshold divided by the days left. {resetsAt, until (today's end), base, allowed}."""
    days = max(1, min(7, -(-(resets_at - now) // DAY)))
    return {"resetsAt": resets_at, "until": resets_at - (days - 1) * DAY, "base": base,
            "allowed": base + max(0.0, THRESHOLD - base) / days}


def limit_action(limits, now, pace=None):
    """('go', None), ('wait', until_epoch), ('pace', (until_epoch, reason)) or ('stop', reason),
    before starting a session. pace: today's share of the weekly window (day_pace)."""
    week = limits.get("seven_day") or {}
    if used_up(week, now):
        return "stop", (f"weekly limit at {round((week.get('utilization') or 1) * 100)}%, "
                        f"resets {clock(week['resetsAt'])}")
    if (WEEK_PACE and pace and pace["resetsAt"] == week.get("resetsAt") and pace["until"] > now
            and (week.get("utilization") or 0) >= pace["allowed"] - 1e-9):
        return "pace", (pace["until"] + MARGIN,
                        f"today's share of the week is used (week at {round(week['utilization'] * 100)}%, "
                        f"today's pace {round(pace['allowed'] * 100)}%)")
    full = [w["resetsAt"] for w in limits.values() if used_up(w, now)]
    if full:
        return "wait", max(full) + MARGIN
    return "go", None


def limit_wait(limits, now, pace=None):
    """(until_epoch, why) when no session may start before then, or None. why is '' for the
    5-hour window; for the weekly window it says so and the wait lasts until the week resets;
    for the pace, until the next day (a once run stops on either instead)."""
    action, arg = limit_action(limits, now, pace)
    if action == "wait":
        return arg, ""
    if action == "pace":
        return arg
    if action == "stop":
        return limits["seven_day"]["resetsAt"] + MARGIN, arg
    return None
