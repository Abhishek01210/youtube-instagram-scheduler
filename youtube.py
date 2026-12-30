import re
from datetime import datetime
import time
from urllib.parse import urlsplit
import requests
from planner import IST, instant, utc

API = "https://www.googleapis.com/youtube/v3/"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
CHUNK = 8 * 1024 * 1024

def require(response):
    if not response.ok or response.status_code >= 300:
        try:
            detail = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            detail = response.reason
        raise RuntimeError(f"YouTube returned HTTP {response.status_code}: {detail}")
    return response.json()


def fetch(session, endpoint, **params):
    for attempt in range(4):
        try:
            response = session.get(API + endpoint, params=params, timeout=45)
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == 3:
                return require(response)
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)


def pages(session, endpoint, **params):
    while True:
        page = fetch(session, endpoint, maxResults=50, **params)
        yield page.get("items", [])
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]


def channel_info(session):
    items = fetch(session, "channels", part="snippet,contentDetails", mine="true")["items"]
    if len(items) != 1:
        raise ValueError("Sign in with one YouTube channel and preview again.")
    item = items[0]
    return item["id"], item["snippet"]["title"], item["contentDetails"]["relatedPlaylists"]["uploads"]


def release(video):
    status = video["status"]
    live = video.get("liveStreamingDetails", {})
    if status.get("uploadStatus") in ("deleted", "failed", "rejected"):
        return None
    value = (status.get("publishAt") or live.get("actualStartTime") or
             live.get("scheduledStartTime") or video["snippet"]["publishedAt"])
    return instant(value)


def calendar(session, playlist, records, scheduled=None):
    known = {r["id"]: r for r in records.values() if r.get("id")}
    events = []
    seen = set()

    def collect(ids, from_playlist):
        if not ids:
            return
        items = fetch(session, "videos", id=",".join(ids), part="snippet,status,liveStreamingDetails",
                      fields="items(id,snippet(title,publishedAt),status,liveStreamingDetails)")["items"]
        found = {v["id"] for v in items}
        if from_playlist and set(ids) - found:
            raise ValueError("YouTube omitted a video from the channel scan. Refresh the preview before scheduling.")
        for video in items:
            vid = video["id"]
            if vid in seen:
                continue
            seen.add(vid)
            record = known.get(vid)
            status = video["status"]
            if record and record["state"] == "staged":
                if status["privacyStatus"] == "private" and not status.get("publishAt"):
                    continue
                # Includes a schedule accepted before a previous connection was lost.
                record["state"] = "scheduled"
            event = release(video)
            if event:
                events.append(event)
                if scheduled is not None and status.get('publishAt'):
                    scheduled[vid] = (video["snippet"]["title"], event)

    for items in pages(session, "playlistItems", playlistId=playlist, part="contentDetails",
                       fields="nextPageToken,items(contentDetails/videoId)"):
        collect([i["contentDetails"]["videoId"] for i in items], True)
    missing = list(known.keys() - seen)
    for pos in range(0, len(missing), 50):
        collect(missing[pos:pos + 50], False)
    return events


def metadata(title, settings):
    snippet = dict(title=title, description=settings["description"],
                   categoryId=settings["category"].split()[0],
                   tags=[s.strip() for s in settings["tags"].split(",") if s.strip()])
    for field, prop in (("language", "defaultLanguage"), ("audio", "defaultAudioLanguage")):
        if settings[field].strip():
            snippet[prop] = settings[field].strip()
    return {"snippet": snippet,
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": settings["kids"],
                       "containsSyntheticMedia": settings["synthetic"]},
            "paidProductPlacementDetails": {"hasPaidProductPlacement": settings["paid"]}}


def private_upload(session, clip, body, records, persist, report):
    record = records.get(clip.key, {})
    if record.get("id"):
        return record["id"]
    uri = record.get("session")
    if not uri:
        response = session.post(UPLOAD, params={"uploadType": "resumable", "part": ",".join(body)},
                                headers={"X-Upload-Content-Length": str(clip.size),
                                         "X-Upload-Content-Type": "application/octet-stream"},
                                json=body, timeout=60, allow_redirects=False)
        if response.status_code not in (200, 201):
            require(response)
        uri = response.headers["Location"]
        record.update(state="sending", session=uri, title=clip.title)
        persist()
    url = urlsplit(uri)
    if url.scheme != "https" or not (url.hostname or "").endswith(".googleapis.com"):
        raise ValueError("Unrecognized YouTube upload session address.")
    query = True
    offset = failures = 0
    with clip.open() as media:
        while True:
            if query:
                block, span = b"", f"bytes */{clip.size}"
            else:
                media.seek(offset)
                block = media.read(min(CHUNK, clip.size - offset))
                if not block:
                    raise ValueError("Unexpected end of file or incomplete upload acknowledgement.")
                span = f"bytes {offset}-{offset + len(block) - 1}/{clip.size}"
            try:
                response = session.put(uri, data=block, headers={"Content-Range": span,
                                       "Content-Type": "application/octet-stream"},
                                       timeout=(20, 180), allow_redirects=False)
                if response.status_code in (200, 201):
                    vid = require(response)["id"]
                    record.update(id=vid, state="staged")
                    record.pop("session", None)
                    persist()
                    return vid
                if response.status_code == 308:
                    received = response.headers.get("Range", "")
                    match = re.fullmatch(r"bytes=0-(\d+)", received)
                    if received and not match:
                        raise ValueError("Invalid upload offset from YouTube.")
                    new_offset = int(match.group(1)) + 1 if match else 0
                    if not query and new_offset <= offset:
                        raise ValueError("YouTube did not acknowledge the chunk. Preview again to resume.")
                    offset = new_offset
                    if not query:
                        failures = 0
                    query = False
                    report(f"{clip.title}  ·  {offset * 100 // clip.size}%")
                    continue
                if response.status_code in (404, 410):
                    raise ValueError(f"The upload session for {clip.title} expired. Check Studio for a private copy, "
                                     "then use Recover upload on the Details tab.")
                if response.status_code not in (429, 500, 502, 503, 504):
                    require(response)
            except (requests.ConnectionError, requests.Timeout):
                pass
            failures += 1
            if failures > 5:
                raise RuntimeError("Connection interrupted. Preview these files again to resume the upload.")
            time.sleep(2 ** failures)
            query = True


def schedule(session, vid, slot, body):
    if slot <= datetime.now(IST):
        raise ValueError("The slot passed during upload. Your private upload is saved. Preview again.")
    body["status"].update(publishAt=utc(slot), embeddable=True, license="youtube", publicStatsViewable=True)
    response = require(session.put(API + "videos", params={"part": ",".join(body)},
                                   json={"id": vid, **body}, timeout=60))
    status = response["status"]
    if (status.get("privacyStatus") != "private" or not status.get("publishAt") or
            instant(status["publishAt"]) != slot or status.get("uploadStatus") in ("failed", "rejected")):
        raise ValueError(f"Schedule was not confirmed. Inspect video {vid} in YouTube Studio.")
