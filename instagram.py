from collections import deque
from contextlib import contextmanager
from io import BytesIO
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
import requests
import shutil
import subprocess
import tempfile
from pathlib import Path
from time import sleep
from planner import IST

VERSION = "v27.0"
NEW_YORK_LOCATION_ID = "108424279189115"
GRAPH = f"https://graph.facebook.com/{VERSION}/"
MORNING = time(4, 30)
EVENING = time(23, 30)


def failure_reason(exc):
    if isinstance(exc, requests.Timeout):
        return "Network timeout"
    if isinstance(exc, requests.HTTPError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, requests.ConnectionError):
        return "Connection interrupted"
    if isinstance(exc, (ValueError, RuntimeError, OSError)):
        message = " ".join(str(exc).split())
        if not any(word in message.lower() for word in ("http://", "https://", "bearer", "access_token", "oauth ")):
            return message[:130]
    return type(exc).__name__


def regular_day(clip, day):
    return day.weekday() != 0 and (clip.kind == "Short" or day.weekday() in (2, 5))


def clocks(day, fixed):
    if fixed is not None:
        return (fixed,)
    if day.weekday() == 5:
        return (MORNING, EVENING)
    return (EVENING if day.weekday() == 6 else MORNING,)


def valid_slot(clip, slot):
    local = slot.astimezone(IST)
    return (regular_day(clip, local.date()) and local.time() in clocks(local.date(), None)
            and (clip.kind == "Short" or local.time() == MORNING))


def marks(slot, kind):
    local = slot.astimezone(IST)
    evening = local.weekday() == 5 and local.hour >= 12
    return {(local.date(), int(evening))}


def plan(clips, occupied, omitted, now, fixed=None):
    videos = deque(c for c in clips if c.kind == "Video")
    shorts = deque(c for c in clips if c.kind == "Short")
    blocked = set(occupied)
    day = now.astimezone(IST).date()
    result = []
    while videos or shorts:
        if day.weekday() != 0 and day not in omitted:
            for clock in clocks(day, fixed):
                slot = datetime.combine(day, clock, IST)
                for queue in (videos, shorts):
                    if not queue or not regular_day(queue[0], day):
                        continue
                    if fixed is None and day.weekday() == 5 and clock == EVENING and queue is videos:
                        continue
                    needed = marks(slot, queue[0].kind)
                    if slot > now and blocked.isdisjoint(needed):
                        blocked.update(needed)
                        result.append((queue.popleft(), slot))
                        break
        day += timedelta(days=1)
    return result


class DriveStream:
    """Give requests a known content length while reading one Drive response."""
    def __init__(self, response, size):
        self.response = response
        self.size = size
        self.remaining = size

    def __len__(self):
        return self.size

    def read(self, size=-1):
        if not self.remaining or size == 0:
            return b""
        count = min(self.remaining, 1024 * 1024)
        if size is not None and size > 0:
            count = min(count, size)
        block = self.response.raw.read(count)
        if not block:
            raise IOError("Incomplete Drive download")
        self.remaining -= len(block)
        return block


@contextmanager
def upload_source(clip):
    # Avoid pausing Meta's upload connection for each Drive request.
    if clip.size > 128 * 1024 * 1024:
        with clip.client.get(clip.url, params={"alt": "media"}, stream=True,
                             headers={"Accept-Encoding": "identity"}, timeout=(20, 120)) as response:
            response.raise_for_status()
            if int(response.headers.get("Content-Length", clip.size)) != clip.size:
                raise ValueError("Drive file size changed")
            yield DriveStream(response, clip.size)
        return
    with clip.open() as source:
        with BytesIO() as buffer:
            while block := source.read(8 * 1024 * 1024):
                buffer.write(block)
            if buffer.tell() != clip.size:
                raise ValueError("Incomplete Drive download")
            buffer.seek(0)
            yield buffer


@contextmanager
def compressed_source(clip):
    executable = shutil.which("ffmpeg")
    if not executable:
        import imageio_ffmpeg
        executable = imageio_ffmpeg.get_ffmpeg_exe()
    print("Preparing a temporary H.264 copy for Instagram...", flush=True)
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "source.mp4"
        output = Path(folder) / "reel.mp4"
        with clip.open() as reader, source.open("wb") as stream:
            shutil.copyfileobj(reader, stream, length=1024 * 1024)
        if source.stat().st_size != clip.size:
            raise IOError("Incomplete Drive download")
        result = subprocess.run([
            executable, "-nostdin", "-v", "error", "-threads", "2", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-crf", "25", "-maxrate", "3M", "-bufsize", "6M", "-c:a", "aac",
            "-b:a", "112k", "-ar", "48000", "-movflags", "+faststart", str(output)
        ], capture_output=True, timeout=1200)
        if result.returncode or not output.stat().st_size:
            raise RuntimeError("FFmpeg could not prepare the Instagram copy")
        with output.open("rb") as media:
            yield media, output.stat().st_size


class Meta:
    def __init__(self, account, token):
        self.account = account
        self.token = token

    def call(self, method, path, **kwargs):
        response = requests.request(method, GRAPH + path, headers={"Authorization": "Bearer " + self.token},
                                    timeout=(15, 60), **kwargs)
        return self.result(response)

    @staticmethod
    def result(response):
        if not 200 <= response.status_code < 300:
            try:
                body = response.json()
                detail = body.get("error") or body.get("debug_info") or body
                message = detail.get("message") or detail.get("error_user_msg") or detail.get("type") or response.reason
            except (ValueError, KeyError, TypeError, AttributeError):
                message = response.reason
            if response.status_code == 429 or response.status_code >= 500:
                raise requests.ConnectionError(f"Meta HTTP {response.status_code}: {message}")
            raise RuntimeError(f"Meta HTTP {response.status_code}: {message}")
        return response.json()

    def identity(self):
        user = self.call("GET", self.account, params={"fields":"id,username"})
        if str(user["id"]) != self.account or not user.get("username"):
            raise ValueError("The token did not resolve the requested Instagram professional account.")
        return user["username"]

    def posted_slots(self, now):
        # Only today can conflict with future plans. Paginate all today's media.
        params = {"fields":"id,timestamp,media_product_type", "limit":100}
        today = now.astimezone(IST).date()
        occupied = set()

        while True:
            page = self.call("GET", self.account + "/media", params=params)
            for item in page["data"]:
                slot = datetime.fromisoformat(item["timestamp"]).astimezone(IST)
                if slot.date() < today:
                    return occupied
                if item["media_product_type"] != "REELS":
                    continue

                occupied.update(marks(slot, None))

            paging = page.get("paging", {})
            if not paging.get("next"):
                return occupied
            params["after"] = paging["cursors"]["after"]

    def prepare(self, clip, caption, *, compact=False):
        if compact:
            with compressed_source(clip) as (media, size):
                return self.transfer(clip, caption, media, size)
        print("Reading Instagram video from Drive...", flush=True)
        with upload_source(clip) as media:
            return self.transfer(clip, caption, media, clip.size)

    def transfer(self, clip, caption, media, size):
        print("Creating Instagram container...", flush=True)
        clip.check()
        payload = {"media_type":"REELS", "upload_type":"resumable", "caption":caption, "share_to_feed":"true", "location_id":NEW_YORK_LOCATION_ID}
        data = self.call("POST", self.account + "/media", data=payload)
        container = str(data["id"])
        if not container.isascii() or not container.isdigit():
            raise ValueError("Meta returned an invalid media container ID.")
        uri = data.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{VERSION}/{container}"
        parsed = urlsplit(uri)
        if parsed.scheme != "https" or parsed.netloc != "rupload.facebook.com" or not parsed.path.startswith("/ig-api-upload/"):
            raise ValueError("Meta returned an unexpected upload destination.")
        print(f"Transferring {size / 1_000_000:.1f} MB to Instagram...", flush=True)
        try:
            response = requests.post(uri, data=media, headers={"Authorization":"OAuth " + self.token,
                "offset":"0", "file_size":str(size), "Content-Type":"application/octet-stream"},
                timeout=(20,300), allow_redirects=False)
            uploaded = self.result(response)
            if uploaded.get("success") is not True:
                raise ValueError("Meta did not confirm the Reel upload.")
        except (RuntimeError, requests.ConnectionError, requests.Timeout, ValueError) as exc:
            if isinstance(exc, RuntimeError) and "Request processing failed" not in str(exc):
                raise RuntimeError("Instagram transfer: " + failure_reason(exc)) from exc
            print("Transfer response uncertain. Checking Meta processing status...", flush=True)
            for delay in (0, 10, 20, 30, 30):
                sleep(delay)
                state = self.status(container)["status_code"]
                print("Instagram status:", state, flush=True)
                if state != "IN_PROGRESS":
                    break
            if state != "FINISHED":
                raise RuntimeError(f"Instagram transfer: {failure_reason(exc)} ({state})") from exc
        clip.check()
        return container

    def status(self, container):
        return self.call("GET", container, params={"fields":"status_code,status"})

    def publish(self, container):
        return self.call("POST", self.account + "/media_publish", data={"creation_id":container})["id"]


def caption(clip, description):
    value = (clip.title + "\n\n" + description.strip()).rstrip()
    if len(value) > 2200:
        raise ValueError(f"Instagram caption for {clip.title} exceeds 2,200 characters.")
    return value


