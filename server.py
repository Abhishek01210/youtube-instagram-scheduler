import base64
import hmac
import json
import os
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import drive
import gaming
import instagram as ig
import youtube as yt
from planner import IST, instant, plan

env = os.environ
lock = threading.Lock()
last_progress = time.monotonic()
failure = ""
running = False


REQUIRED = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "DRIVE_REFRESH_TOKEN",
            "YT_REFRESH_TOKEN", "CHANNEL_ID", "IG_ID", "STATE_ID", "WAKE_SECRET",
            "YOUTUBE_SETTINGS", "IG_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
LLM = ("LLM_CHAT_URL", "LLM_MODEL", "LLM_API_KEY")
CONFIG_KEYS = REQUIRED + LLM + ("YOUTUBE_WEEK", "IG_DESCRIPTION", "IG_OMIT")


def load_config():
    encoded = env.pop("SCHEDULER_CONFIG", "").strip()
    if encoded:
        try:
            values = json.loads(base64.b64decode(encoded, validate=True))
            if not isinstance(values, dict) or any(
                    key not in CONFIG_KEYS or not isinstance(value, str) or "\x00" in value
                    for key, value in values.items()):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("Invalid SCHEDULER_CONFIG. Copy it again from Windows.") from None
        env.update(values)
    needed = REQUIRED + (LLM if any(env.get(k) for k in LLM) else ())
    missing = [k for k in needed if not env.get(k, "").strip()]
    if missing:
        raise ValueError("Missing scheduler settings: " + ", ".join(missing))
    if len(env["WAKE_SECRET"]) < 32:
        raise ValueError("Set WAKE_SECRET")


def now():
    return datetime.now(IST)


def progress(*args):
    global last_progress
    last_progress = time.monotonic()


def telegram(message):
    url = f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/sendMessage"
    payload = {"chat_id":env["TELEGRAM_CHAT_ID"], "text":message}
    response = requests.post(url, json=payload, timeout=25)
    if response.status_code == 429:
        delay = response.json().get("parameters", {}).get("retry_after", 1)
        if 0 <= delay <= 30:
            time.sleep(delay + 1)
            response = requests.post(url, json=payload, timeout=25)
    response.raise_for_status()
    return response.json()["result"]["message_id"]


def scan_key(t):
    boundary = t.replace(hour=15 if t.hour >= 15 else 3, minute=0, second=0, microsecond=0)
    if boundary > t:
        boundary -= timedelta(hours=12)
    return boundary.isoformat()


class StateConflict(Exception):
    """Stop immediately when the durable checkpoint cannot be written."""


class Automation:
    def __init__(self):
        for key in ("TELEGRAM_CHAT_ID", "TELEGRAM_BOT_TOKEN", "IG_TOKEN"):
            if not env.get(key):
                raise ValueError("Missing service configuration")
        self.drive = drive.session("DRIVE")
        self.store = drive.State(self.drive)
        self.data = self.store.data
        self.jobs = self.data["jobs"]
        self.yt = drive.session("YT")
        self.meta = ig.Meta(env["IG_ID"], env["IG_TOKEN"])
        self.settings = json.loads(env["YOUTUBE_SETTINGS"])
        self.ig_omit = {date.fromisoformat(d) for d in env.get("IG_OMIT","").split()}
        self.ig_omit.update(date.fromisoformat(d) for d in self.data.get("instagram_reserved", []))
        self.yt_omit = {date.fromisoformat(d) for d in self.settings["omitted"].split()}
        self.week = json.loads(env.get("YOUTUBE_WEEK","[[0,1,2,3,4,5,6],[2,5]]"))
        if (len(self.week) != 2 or not self.week[1] or
                not set(self.week[1]) <= set(self.week[0]) <= set(range(7))):
            raise ValueError("Invalid weekly schedule")
        if self.data["channel"] != env["CHANNEL_ID"] or self.data["instagram"] != env["IG_ID"]:
            raise ValueError("Account mismatch")
        if len(self.data["folders"]) != 2 or len(set(self.data["folders"].values())) != 2:
            raise ValueError("Invalid input folders")

    def save(self):
        try:
            self.store.save()
        except Exception as exc:
            raise StateConflict() from exc
        progress()

    def scan(self, stamp):
        for kind, folder in self.data["folders"].items():
            for file in drive.children(self.drive, folder):
                if file["id"] in self.jobs or not file["mimeType"].startswith("video/"):
                    continue
                if not file.get("md5Checksum") or not int(file.get("size", 0)):
                    raise ValueError("Incomplete source")
                self.jobs[file["id"]] = dict(file, kind=kind, youtube={}, instagram={})
        self.data["scan"] = stamp
        self.save()

    def notify(self, clip, platform):
        job = clip.job
        result = job[platform]
        if result.get("sent") or not result.get("done"):
            return
        action, label = ("scheduled","YouTube") if platform=="youtube" else ("uploaded","Instagram")
        when = instant(result["done"]).strftime("%d %b %Y %I:%M %p IST")
        result["sent"] = telegram(f"{clip.title} has been {action} on {label} at {when}.")
        self.save()

    def youtube(self, clips):
        cid, _, playlist = yt.channel_info(self.yt)
        if cid != env["CHANNEL_ID"]:
            raise ValueError("Wrong channel")
        records = {k:j["youtube"] for k,j in self.jobs.items() if not j["youtube"].get("done")}
        events = yt.calendar(self.yt, playlist, records)
        events.extend(instant(j["youtube"]["done"]) for j in self.jobs.values()
                      if j["youtube"].get("done") and instant(j["youtube"]["done"]) > now())
        for c in clips:
            record = records[c.key]
            if record.get("id"):
                video = yt.fetch(self.yt, "videos", id=record["id"], part="status,snippet")["items"][0]
                status = video["status"]
                if video["snippet"]["channelId"] != cid or status["privacyStatus"] != "private":
                    raise ValueError("Review channel upload")
                if status.get("publishAt"):
                    record["done"] = instant(status["publishAt"]).isoformat()
                    self.save()
        pending = [c for c in clips if not records[c.key].get("done")]
        fixed = self.settings["fixed"]
        clock = None if fixed.startswith("Alternate") else datetime.strptime(fixed,"%H:%M").time()
        rows = plan(pending, events, now(), secrets.choice((9,13)), self.yt_omit, clock,
                    self.week)
        for c, slot in rows:
            try:
                self.upload_one(c, slot, records, playlist)
            except StateConflict:
                raise
            except Exception:
                self.errors.add(self.stage)

    def upload_one(self, c, slot, records, playlist):
        self.stage = f"YouTube upload blocked for {c.title[:80]}"
        record = records[c.key]
        if "selection" not in record:
            self.stage = f"Game metadata lookup blocked for {c.title[:80]}"
            record["selection"] = {"game":gaming.identify(c.title)}
            self.save()
        self.stage = f"YouTube upload blocked for {c.title[:80]}"
        title, settings, game = gaming.metadata(c.title, self.settings, selection=record["selection"])
        records[c.key].update(game=game, display_title=title)
        body = yt.metadata(title, settings)
        vid = yt.private_upload(self.yt, c, body, records, self.save, progress)
        self.stage = f"YouTube scheduling blocked for {c.title[:80]}"
        c.check()
        current = yt.calendar(self.yt, playlist, records)
        if records[c.key]["state"] != "staged" or slot.date() in {d.date() for d in current}:
            raise ValueError("Calendar changed")
        yt.schedule(self.yt, vid, slot, body)
        records[c.key].update(state="scheduled", done=slot.isoformat())
        self.save()
        self.deliver(c, "youtube")
        self.instagram_due()

    def deliver(self, clip, platform):
        try:
            self.notify(clip, platform)
        except requests.RequestException:
            self.errors.add("Telegram delivery")

    def reconcile_instagram(self):
        reserved = set()
        waiting = []
        for job in self.jobs.values():
            reel = job["instagram"]
            if reel.get("done") or reel.get("state") == "publishing":
                stamp = reel.get("done") or reel["slot"]
                reserved.update(ig.marks(instant(stamp), job["kind"]))
        for clip in self.clips:
            reel = clip.job["instagram"]
            if reel.get("done") or reel.get("state") == "publishing":
                continue
            if reel.get("slot"):
                due = instant(reel["slot"])
                marks = ig.marks(due, clip.kind)
                if (ig.valid_slot(clip, due) and due.date() not in self.ig_omit
                        and reserved.isdisjoint(marks)):
                    reserved.update(marks)
                    continue
                reel.clear()
            waiting.append(clip)
        if waiting:
            self.book(waiting)

    def book(self, clips):
        self.meta.identity()
        occupied = self.meta.posted_slots(now())
        for job in self.jobs.values():
            slot = job["instagram"].get("done") or job["instagram"].get("slot")
            if slot:
                occupied.update(ig.marks(instant(slot), job["kind"]))
        for clip, slot in ig.plan(clips, occupied, self.ig_omit, now()):
            clip.job["instagram"].update(slot=slot.isoformat(), state="queued")
        self.save()

    def confirm_instagram(self, job, timestamp):
        job.update(done=timestamp, state="published")
        # Saturday's confirmed timestamp blocks just its own slot via reconcile_instagram.
        day = instant(timestamp).date()
        if day.weekday() != 5:
            dates = set(self.data.get("instagram_reserved", []))
            self.data["instagram_reserved"] = sorted(dates | {day.isoformat()})
            self.ig_omit.add(day)
        self.save()

    def prepare_reel(self, clip, job, checkpoint):
        """Advance one unpublished attempt. Persist retries across scheduled ticks."""
        if job["state"] == "failed":
            raise RuntimeError(job.get("failure", "Reel processing failed"))
        if job["state"] == "queued":
            if job.get("retry_at") and now() < instant(job["retry_at"]):
                return
            clip.check()
            caption = ig.caption(clip, env.get("IG_DESCRIPTION", self.settings["description"]))
            attempt = job.get("attempts", 0) + 1
            if attempt > 4:
                raise RuntimeError("Instagram attempts exhausted")
            job.update(attempts=attempt)
            job.pop("retry_at", None)
            checkpoint()
            print("Instagram attempt", attempt, "of 4", "compressed" if attempt == 4 else "original", flush=True)
            try:
                container = self.meta.prepare(clip, caption, compact=attempt == 4)
            except Exception as exc:
                self.retry_reel(job, ig.failure_reason(exc), checkpoint)
                return
            job.update(container=container, state="processing", processing_since=now().isoformat())
            checkpoint()
        if job["state"] == "processing":
            status = self.meta.status(job["container"])["status_code"]
            if status == "FINISHED":
                job["state"] = "ready"
                checkpoint()
            elif status in ("EXPIRED", "ERROR"):
                self.retry_reel(job, "Meta processing " + status, checkpoint)
            elif status == "IN_PROGRESS" and job.get("processing_since"):
                if now() - instant(job["processing_since"]) >= timedelta(minutes=5):
                    self.retry_reel(job, "Meta processing timed out", checkpoint)

    def retry_reel(self, job, reason, checkpoint):
        attempts = job.setdefault("attempts", 1)
        if attempts >= 4:
            job.update(state="failed", failure="Compressed attempt failed: " + reason[:80])
            checkpoint()
            raise RuntimeError(job["failure"])
        job.pop("container", None)
        job.pop("processing_since", None)
        job.update(state="queued", retry_at=(now() + timedelta(seconds=30)).isoformat())
        checkpoint()
        print("Instagram preparation failed:", reason, "- retry pending", flush=True)

    def publish(self, c, *, live_test=False):
        job = c.job["instagram"]
        due = instant(job["slot"])
        if job["state"] == "publishing":
            status = self.meta.status(job["container"])["status_code"]
            if status == "PUBLISHED":
                self.confirm_instagram(job, job["attempt"])
            elif now() > due + timedelta(minutes=5):
                raise ValueError("Check uncertain publication")
            return
        if (due.weekday() == 0 or (not live_test and not ig.valid_slot(c, due))
                or now() > due + timedelta(minutes=5) or due.date() in self.ig_omit):
            job.clear()
            self.save()
            raise ValueError("Missed Instagram slot")
        if job["state"] == "queued" and ig.marks(due, c.kind) & self.meta.posted_slots(now()):
            job.clear()
            self.save()
            return
        self.prepare_reel(c, job, self.save)
        if job["state"] == "ready":
            seconds = (due-now()).total_seconds()
            if seconds > 70:
                return
            if seconds > 0:
                time.sleep(seconds)
            if ig.marks(due,c.kind) & self.meta.posted_slots(now()):
                job.clear()
                self.save()
                return
            if now().date() != due.date() or now() > due + timedelta(minutes=5):
                raise ValueError("Missed Instagram slot")
            job.update(state="publishing", attempt=now().isoformat())
            self.save()
            try:
                job["media"] = self.meta.publish(job["container"])
            except (requests.ConnectionError, requests.Timeout, ValueError):
                # Read the existing container on the next tick before deciding whether to alert.
                return
            self.confirm_instagram(job, now().isoformat())

    def instagram_due(self):
        for c in self.clips:
            job = c.job["instagram"]
            if job.get("done") or not job.get("slot") or instant(job["slot"]) > now()+timedelta(minutes=30):
                continue
            try:
                self.publish(c)
            except StateConflict:
                raise
            except Exception as exc:
                reason = ig.failure_reason(exc)
                print("Instagram", job.get("state", "pending"), reason, flush=True)
                self.errors.add(f"Instagram release blocked for {c.title[:65]} - {reason}")
            if job.get("done"):
                self.deliver(c, "instagram")

    def run(self):
        self.errors = set()
        stamp = scan_key(now())
        if self.data.get("scan") != stamp and now() - instant(stamp) < timedelta(hours=1):
            try:
                self.scan(stamp)
            except StateConflict:
                raise
            except Exception:
                self.errors.add("Drive input scan blocked")
        self.clips = [drive.Clip(self.drive,j) for j in self.jobs.values() if not j.get("closed")]
        try:
            self.reconcile_instagram()
            self.instagram_due()
        except StateConflict:
            raise
        except Exception:
            self.errors.add("Instagram scheduling blocked")
        waiting = [c for c in self.clips if not c.job["instagram"].get("slot")]
        if waiting and "Instagram scheduling blocked" not in self.errors:
            try:
                self.book(waiting)
            except StateConflict:
                raise
            except Exception:
                self.errors.add("Instagram scheduling blocked")
        pending = [c for c in self.clips if not c.job["youtube"].get("done")]
        if pending:
            self.stage = "YouTube account or calendar blocked"
            try:
                self.youtube(pending)
            except StateConflict:
                raise
            except Exception:
                self.errors.add(self.stage)
        for c in self.clips:
            for platform in ("youtube","instagram"):
                self.deliver(c, platform)
            if all(c.job[p].get("done") for p in ("youtube","instagram")):
                try:
                    c.trash()
                    if all(c.job[p].get("sent") for p in ("youtube","instagram")):
                        c.job["closed"] = True
                        self.save()
                except (requests.RequestException, ValueError):
                    # Cleanup failures do not block uploads or generate WhatsApp noise.
                    print("Drive cleanup deferred for", c.key, flush=True)
        for reason in self.errors - set(self.data.get("alerts", [])) - {"Telegram delivery"}:
            telegram(reason + ". Check the scheduler.")
        if set(self.data.get("alerts", [])) != self.errors:
            self.data["alerts"] = sorted(self.errors)
            self.save()
        if "Telegram delivery" in self.errors:
            raise RuntimeError("Notification blocked")


def run():
    global failure, running
    try:
        Automation().run()
        failure = ""
    except Exception as exc:
        failure = type(exc).__name__
        print("Scheduler blocked:", failure, flush=True)
    finally:
        progress()
        running = False
        lock.release()


def start_tick():
    global running
    if lock.acquire(False):
        progress()
        running = True
        threading.Thread(target=run, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def do_POST(self):
        global running
        if self.path not in ("/tick", "/check") or not hmac.compare_digest(
                self.headers.get("Authorization",""), "Bearer " + env["WAKE_SECRET"]):
            self.send_error(403)
            return
        if self.path == "/tick":
            start_tick()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"busy":running, "blocked":bool(failure) or
                                    (running and time.monotonic()-last_progress > 900)}).encode())


if __name__ == "__main__":
    load_config()
    with ThreadingHTTPServer(("0.0.0.0", int(env.get("PORT","10000"))), Handler) as http:
        print("Scheduler ready. Checking the queue and scheduled windows.", flush=True)
        start_tick()
        http.serve_forever()

