"""Second backup X collector, through Octoparse's "Twitter Scraper (by Account URL)" template (Octoparse Cloud), run
after twscrape and Bright Data for accounts still not read for OP_STALE_HOURS.

Each run takes the OP_ACCOUNTS accounts read longest ago, runs the template for their posts of the last OP_DAYS days
(at most OP_ROWS rows), expands the t.co links in the post text (the template gives no separate link field) and keeps
posts newer than each account's last read that may name a repo, as twitter_twscrape.py does. Rows are counted per month
in data/twitter/octoparse_usage.json and the run stops before OP_MONTHLY (the free plan has 2,000 rows a month).

Octoparse's docs don't show the response JSON of executeTask/exportData, so ids and status are looked up anywhere in
the response and each answer's shape is logged (keys and status only).

Env:  OCTOPARSE_API_KEY (GitHub secret; without it the script does nothing).
      OP_ACCOUNTS (5), OP_DAYS (3), OP_ROWS (100), OP_STALE_HOURS (6), OP_MONTHLY (1900).
Usage: python script/twitter_octoparse.py            # one run
       python script/twitter_octoparse.py --selftest # offline checks
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from twitter_twscrape import DIR, FILE, KEEP_SECONDS, maybe_repo  # noqa: E402

API = "https://openapi.octoparse.com/api/agentTools"
TEMPLATE = "twitter-scraper-by-account-url"
USAGE = os.path.join(DIR, "octoparse_usage.json")
ACCOUNTS_FILE = os.path.join(DIR, "accounts.json")
ACCOUNTS = int(os.environ.get("OP_ACCOUNTS", "5"))
DAYS = int(os.environ.get("OP_DAYS", "3"))
ROWS = int(os.environ.get("OP_ROWS", "100"))
STALE = float(os.environ.get("OP_STALE_HOURS", "6")) * 3600
MONTHLY = int(os.environ.get("OP_MONTHLY", "1900"))
WAIT_SECONDS = 5 * 60
PENDING_SECONDS = 24 * 3600
TCO = re.compile(r"https?://t\.co/\w+")
STATUS_URL = re.compile(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/(\d+)", re.I)


def call(path, body=None, params=None):
    url = f"{API}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"x-api-key": os.environ["OCTOPARSE_API_KEY"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as rep:
            return rep.status, json.loads(rep.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def find(obj, key):
    """The first value of `key` anywhere in a JSON answer (the docs don't say where it sits)."""
    if isinstance(obj, dict):
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for x in obj:
            found = find(x, key)
            if found is not None:
                return found
    return None


def outline(obj, depth=0):
    """Keys and short scalar values of an answer, for the log; never long text."""
    if isinstance(obj, dict) and depth < 3:
        return {k: outline(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return f"[{len(obj)} items]"
    return obj if isinstance(obj, (int, float, bool)) or obj is None or len(str(obj)) <= 40 else f"<{len(str(obj))} chars>"


def expand(url, cache):
    """Where a t.co link points (t.co redirects without a login); the link itself when that fails."""
    if url not in cache:
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as rep:
                cache[url] = rep.url
        except Exception:
            cache[url] = url
    return cache[url]


def shape(row: dict, user: str, links: list) -> dict | None:
    """A template row -> the stored entry (same fields as twitter_twscrape.shape)."""
    m = STATUS_URL.search(str(row.get("Tweet_URL") or ""))
    tid = str(row.get("Tweet_ID") or (m.group(2) if m else ""))
    if not tid.isdigit():
        return None
    try:
        ts = int(datetime.fromisoformat(str(row.get("Posted_Time"))).timestamp())
    except ValueError:
        ts = 0
    likes = str(row.get("Likes_Count") or "0").replace(",", "")
    return {"id": tid, "user": user, "time": ts, "text": str(row.get("Tweet_Content") or ""), "urls": links,
            "likes": int(likes) if likes.isdigit() else 0}


def rows_of(answer) -> list | None:
    """The rows in an exportData answer: inline rows, else the exported JSON file."""
    for key in ("rows", "dataList", "list", "items"):
        found = find(answer, key)
        if isinstance(found, list) and found and isinstance(found[0], dict) and "Tweet_Content" in found[0]:
            return found
    url = find(answer, "exportFileUrl")
    if not url:
        found = find(answer, "sampleData")
        return found if isinstance(found, list) else None
    with urllib.request.urlopen(url, timeout=120) as rep:
        data = json.loads(rep.read().decode("utf-8-sig"))
    return data if isinstance(data, list) else find(data, "data") or []


def start(users: list) -> dict | None:
    """Starts the template for these accounts; the task to collect later, or None."""
    today = datetime.now(timezone.utc).date()
    params = {"twitter_Account_URLs": [f"https://x.com/{u}" for u in users],
              "start_Date": str(today - timedelta(days=DAYS)), "end_Date": str(today + timedelta(days=1)),
              "scraping_Mode": "day", "language": "any"}
    status, answer = call("/executeTask", {"templateName": TEMPLATE, "taskName": f"x backup {today}",
                                           "parameters": json.dumps(params), "maxCollectedRows": ROWS})
    print(f"octoparse executeTask: HTTP {status} {json.dumps(outline(answer))[:800]}")
    task, lot = find(answer, "taskId"), find(answer, "lotNo")
    if status != 200 or not task or str(find(answer, "status")) in ("invalid", "start_failed", "failed"):
        return None
    return {"taskId": task, "lotNo": lot, "users": users, "started": int(time.time())}


def check(task: dict, wait: int) -> list | str | None:
    """The task's rows once exported; "waiting" while Octoparse still collects; None when it failed."""
    end = time.time() + wait
    while True:
        q = {"taskId": task["taskId"], "exportFileType": "JSON", **({"lotNo": task["lotNo"]} if task.get("lotNo") else {})}
        status, answer = call("/exportData", params=q)
        state = str(find(answer, "status"))
        # Until the cloud run has collected, Octoparse answers "failed"/NoDataToExport with recoverable: true.
        if state in ("collecting", "exporting", "accepted", "ready", "running") or (
                state == "failed" and find(answer, "recoverable") is True):
            if time.time() >= end:
                return "waiting"
            time.sleep(30)
            continue
        print(f"octoparse exportData: HTTP {status} {json.dumps(outline(answer))[:800]}")
        if state == "no_data":
            return []
        return rows_of(answer) if state == "exported" else None


def main():
    if not os.environ.get("OCTOPARSE_API_KEY"):
        print("octoparse: no OCTOPARSE_API_KEY, skipped")
        return
    now = int(time.time())
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = json.load(open(USAGE, encoding="utf-8")) if os.path.exists(USAGE) else {}
    saved = json.load(open(FILE, encoding="utf-8"))
    read_until = saved.setdefault("readUntil", {})
    # Free cloud runs can queue for a long time, so a run started here is collected by a later run.
    task = usage.get("pending")
    if not task:
        if usage.get(month, 0) + ROWS > MONTHLY:
            print(f"octoparse: {usage.get(month, 0)} of {MONTHLY} rows used in {month}; skipped")
            return
        accounts = json.load(open(ACCOUNTS_FILE, encoding="utf-8"))
        users = [u for u in sorted(accounts, key=lambda u: read_until.get(u, 0)) if now - read_until.get(u, 0) > STALE][:ACCOUNTS]
        if not users:
            print("octoparse: every account read recently")
            return
        print(f"octoparse: {len(users)} accounts: {', '.join(users)}")
        task = start(users)
        if not task:
            return
    rows = check(task, WAIT_SECONDS)
    if rows == "waiting":
        if now - task["started"] > PENDING_SECONDS:
            print(f"octoparse: task {task['taskId']} not exported after {PENDING_SECONDS // 3600} hours; dropped")
            usage.pop("pending", None)
        else:
            print(f"octoparse: task {task['taskId']} still collecting; a later run collects it")
            usage["pending"] = task
        json.dump(usage, open(USAGE, "w", encoding="utf-8"), indent=1)
        return
    usage.pop("pending", None)
    if rows is None:
        json.dump(usage, open(USAGE, "w", encoding="utf-8"), indent=1)
        return
    usage[month] = usage.get(month, 0) + len(rows)
    by_user = {u.lower(): u for u in task["users"]}
    by_id = {t["id"]: t for t in saved.get("tweets", [])}
    cache, added = {}, 0
    for row in rows:
        m = STATUS_URL.search(str(row.get("Tweet_URL") or ""))
        user = by_user.get(str(row.get("User_Handle") or (m.group(1) if m else "")).lstrip("@").lower())
        if not user:
            continue
        entry = shape(row, user, [])
        if not entry:
            continue
        until = read_until.get(user, 0)
        read_until[user] = max(until, entry["time"])
        if entry["id"] in by_id or entry["time"] <= until:
            continue
        entry["urls"] = [expand(u, cache) for u in TCO.findall(entry["text"])]
        if maybe_repo(entry):
            by_id[entry["id"]] = entry
            added += 1
    saved["tweets"] = sorted((t for t in by_id.values() if t["time"] >= now - KEEP_SECONDS), key=lambda t: t["time"], reverse=True)
    saved["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    json.dump(saved, open(FILE, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(usage, open(USAGE, "w", encoding="utf-8"), indent=1)
    print(f"octoparse: {len(rows)} rows, +{added} posts; {usage[month]} of {MONTHLY} rows used in {month}")


def selftest():
    row = {"Tweet_Content": "try https://t.co/abc", "Posted_Time": "2025-12-31 17:50:42+00:00", "Tweet_ID": "2006422776807408036",
           "Tweet_URL": "https://x.com/lookdotfun/status/2006422776807408036", "Likes_Count": "1,695", "User_Handle": "lookdotfun"}
    e = shape(row, "lookdotfun", ["https://github.com/a/b"])
    assert e == {"id": "2006422776807408036", "user": "lookdotfun", "time": 1767203442, "text": "try https://t.co/abc",
                 "urls": ["https://github.com/a/b"], "likes": 1695}, e
    assert shape({**row, "Tweet_ID": ""}, "lookdotfun", [])["id"] == "2006422776807408036"
    assert shape({"Tweet_ID": "x"}, "u", []) is None
    assert find({"data": {"result": [{"taskId": "t1", "lotNo": 7}]}}, "taskId") == "t1"
    assert find({"data": {"lotNo": 7}}, "lotNo") == 7
    assert outline({"a": "x" * 50, "b": [1, 2]}) == {"a": "<50 chars>", "b": "[2 items]"}
    assert TCO.findall("see https://t.co/sBCk7lrrBp and https://t.co/X1") == ["https://t.co/sBCk7lrrBp", "https://t.co/X1"]
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
