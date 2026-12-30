from collections import deque
from datetime import datetime,time,timedelta,timezone
IST = timezone(timedelta(hours=5, minutes=30), "IST")

def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(IST)


def utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


DEFAULT_WEEK = (tuple(range(7)), (2, 5))


def eligible(clip, day, week):
    return day.weekday() in week[1 if clip.kind == "Video" else 0]


def plan(clips, events, now, first_hour, omitted=(), fixed_time=None, week=DEFAULT_WEEK):
    videos = deque(c for c in clips if c.kind == "Video")
    shorts = deque(c for c in clips if c.kind == "Short")
    releases = {}
    for event in events:
        local = event.astimezone(IST)
        day = local.date()
        releases[day] = max(local, releases.get(day, local))
    now = now.astimezone(IST)
    day = now.date()
    earlier = [t for d, t in releases.items() if d < day]
    previous = max(earlier, default=None)
    result = []
    while videos or shorts:
        hour = first_hour
        if previous and (previous.hour, previous.minute) in ((9, 0), (13, 0)):
            hour = 13 if previous.hour == 9 else 9
        queue = videos if day.weekday() in week[1] and videos else shorts
        if day in releases:
            previous = releases[day]
        elif queue and day not in omitted and eligible(queue[0], day, week):
            slot = datetime.combine(day, fixed_time or time(hour), IST)
            # When no prior slot constrains the sequence, use today's remaining slot.
            if fixed_time is None and (not previous or (previous.hour, previous.minute) not in ((9, 0), (13, 0))) and slot <= now:
                slot = datetime.combine(day, time(13), IST)
            if slot > now:
                result.append((queue.popleft(), slot))
                previous = slot
        day += timedelta(days=1)
    return result


