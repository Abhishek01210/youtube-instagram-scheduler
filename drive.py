import time
import hashlib
import json
import os
from pathlib import PurePosixPath

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files/"
FIELDS = "id,name,parents,size,md5Checksum,mimeType,trashed,version,headRevisionId"
FOLDER = "application/vnd.google-apps.folder"


def session(prefix):
    return AuthorizedSession(Credentials(
        None, refresh_token=os.environ[prefix + "_REFRESH_TOKEN"],
        client_id=os.environ["GOOGLE_CLIENT_ID"], client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token"))


def checked(response):
    response.raise_for_status()
    return response.json()


def children(client, parent, name=None):
    query = f"'{parent}' in parents and trashed=false"
    if name:
        query += f" and name='{name}'"
    params = dict(q=query, fields=f"nextPageToken,files({FIELDS})", pageSize=1000, orderBy="createdTime")
    while True:
        page = checked(client.get(API, params=params, timeout=45))
        yield from page.get("files", [])
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]


class State:
    def __init__(self, client):
        self.client = client
        self.id = os.environ["STATE_ID"]
        response = client.get(API + "/" + self.id, params={"alt":"media"}, timeout=45)
        self.data = checked(response)
        self.digest = hashlib.md5(response.content).hexdigest()

    def save(self):
        payload = json.dumps(self.data).encode()
        digest = hashlib.md5(payload).hexdigest()
        for delay in (0, 1, 2, 4):
            if delay:
                time.sleep(delay)
            response = self.client.get(API + "/" + self.id,
                params={"fields":"md5Checksum,trashed"}, timeout=30)
            meta = checked(response)
            if meta["trashed"]:
                raise ValueError("State file is in Trash")
            if meta["md5Checksum"] == digest:
                self.digest = digest
                return
            if meta["md5Checksum"] != self.digest:
                continue
            headers = {"Content-Type":"application/json"}
            if response.headers.get("ETag"):
                headers["If-Match"] = response.headers["ETag"]
            saved = self.client.patch(UPLOAD + self.id,
                params={"uploadType":"media", "fields":"md5Checksum"},
                data=payload, timeout=45, headers=headers)
            if saved.status_code == 412:
                continue
            if checked(saved).get("md5Checksum") == digest:
                self.digest = digest
                return
        raise ValueError("Drive queue changed or could not be verified. Restart to reload it.")


class Clip:
    def __init__(self, client, job):
        self.client = client
        self.job = job
        self.key = job["id"]
        self.title = PurePosixPath(job["name"]).stem
        self.kind = job["kind"]
        self.size = int(job["size"])
        self.url = API + "/" + self.key

    def check(self, cleanup=False):
        response = self.client.get(self.url, params={"fields":FIELDS}, timeout=30)
        info = checked(response)
        if cleanup and info["trashed"]:
            return False
        if info["trashed"] or any(info.get(k) != self.job[k] for k in
                ("parents","md5Checksum","size","name","version")):
            raise ValueError("Source changed")
        self.etag = response.headers.get("ETag")
        return True

    def trash(self):
        if self.check(cleanup=True):
            result = checked(self.client.patch(self.url, params={"fields":"trashed"},
                headers={"If-Match":self.etag} if self.etag else {}, json={"trashed":True}, timeout=45))
            if not result["trashed"]:
                raise ValueError("Drive cleanup failed")

    def open(self):
        self.check()
        return Reader(self)


class Reader:
    """Bounded range reads for YouTube resume and Instagram streaming."""
    def __init__(self, clip):
        self.clip = clip
        self.offset = 0
        self.buffer = memoryview(b"")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.buffer = memoryview(b"")

    def __len__(self):
        return self.clip.size

    def tell(self):
        return self.offset

    def seek(self, offset):
        if offset != self.offset:
            self.buffer = memoryview(b"")
            self.offset = offset

    def read(self, size=-1):
        if self.offset >= len(self) or size == 0:
            return b""
        if not self.buffer:
            end = min(len(self), self.offset + 8388608) - 1
            headers = {"Range":f"bytes={self.offset}-{end}", "Accept-Encoding":"identity"}
            with self.clip.client.get(self.clip.url, params={"alt":"media"},
                                      headers=headers, stream=True, timeout=90) as response:
                response.raise_for_status()
                if response.status_code != 206 and (self.offset or end+1 != len(self)):
                    raise IOError("Drive did not honor range")
                self.buffer = memoryview(response.content)
                if len(self.buffer) != end+1-self.offset:
                    raise IOError("Incomplete Drive range")
        if size < 0:
            size = len(self.buffer)
        result, self.buffer = self.buffer[:size], self.buffer[size:]
        self.offset += len(result)
        return bytes(result)

