"""Backup X collector through Bright Data's Web Scraper API (X Posts dataset), for the accounts twscrape couldn't
read: X refuses the cookie session from GitHub's runners most of the time.

Each run takes the BD_ACCOUNTS accounts whose last read (readUntil in data/twitter/tweets.json) is older than
BD_STALE_HOURS, asks Bright Data for each one's BD_POSTS newest posts, keeps those newer than the last read that may
name a repo (same test as twitter_twscrape.py) and moves readUntil forward. Records are counted per month in
data/twitter/brightdata_usage.json and the run stops before BD_MONTHLY (the free tier is 5,000 records a month).

Env:  BRIGHTDATA_API_KEY (GitHub secret; without it the script does nothing).
      BD_ACCOUNTS (default 8), BD_POSTS (default 15), BD_STALE_HOURS (default 6), BD_MONTHLY (default 4500).
Usage: python script/twitter_brightdata.py            # one run
       python script/twitter_brightdata.py --selftest # offline checks
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from twitter_twscrape import DIR, FILE, KEEP_SECONDS, maybe_repo  # noqa: E402

API = "https://api.brightdata.com/datasets/v3"
DATASET = "gd_lwxkxvnf1cynvib9co"  # X (Twitter) - Posts
USAGE = os.path.join(DIR, "brightdata_usage.json")
ACCOUNTS_FILE = os.path.join(DIR, "accounts.json")
ACCOUNTS = int(os.environ.get("BD_ACCOUNTS", "8"))
POSTS = int(os.environ.get("BD_POSTS", "15"))
STALE = float(os.environ.get("BD_STALE_HOURS", "6")) * 3600
MONTHLY = int(os.environ.get("BD_MONTHLY", "4500"))
WAIT_SECONDS = 20 * 60


def call(path, body=None, params=None):
    url = f"{API}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": f"Bearer {os.environ['BRIGHTDATA_API_KEY']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as rep:
            return rep.status, rep.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def epoch(value) -> int:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def shape(rec: dict, user: str) -> dict | None:
    """A Bright Data post record -> the stored entry (same fields as twitter_twscrape.shape)."""
    if not rec.get("id") or rec.get("error"):
        return None
    quoted = rec.get("quoted_post") or {}
    text = str(rec.get("description") or "")
    if isinstance(quoted, dict) and quoted.get("description"):
        text += f" {quoted['description']}"
    urls = [u for u in (rec.get("external_url"), isinstance(quoted, dict) and quoted.get("external_url")) if isinstance(u, str) and u]
    entry = {"id": str(rec["id"]), "user": user, "time": epoch(rec.get("date_posted")),
             "text": text, "urls": urls, "likes": int(rec.get("likes") or 0)}
    # Bright Data fills parent_post_details on ordinary posts too, so it can't tell replies apart; it only links a post
    # to the same author's earlier post as its thread.
    parent = rec.get("parent_post_details") or {}
    if (isinstance(parent, dict) and parent.get("post_id") and str(parent["post_id"]) != entry["id"]
            and str(parent.get("profile_name") or "").lower() == user.lower()):
        entry["conv"] = str(parent["post_id"])
    return entry


STATUS_URL = re.compile(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/", re.I)


def owner(rec: dict, by_user: dict) -> str | None:
    """Which requested account a record belongs to: its user_posted, else the handle in its post link."""
    user = by_user.get(str(rec.get("user_posted") or "").lstrip("@").lower())
    if not user:
        m = STATUS_URL.search(str(rec.get("url") or ""))
        user = by_user.get(m.group(1).lower()) if m else None
    return user


def pick(accounts: list, read_until: dict, now: int) -> list:
    return [u for u in sorted(accounts, key=lambda u: read_until.get(u, 0)) if now - read_until.get(u, 0) > STALE][:ACCOUNTS]


def collect(users: list) -> list | None:
    status, body = call("/trigger", {"input": [{"url": f"https://x.com/{u}", "num_of_posts": POSTS} for u in users]},
                        {"dataset_id": DATASET, "type": "discover_new", "discover_by": "profile_url", "include_errors": "true"})
    if status != 200:
        print(f"brightdata trigger: HTTP {status} {body[:300]!r}")
        return None
    snap = json.loads(body)["snapshot_id"]
    start = time.time()
    while time.time() - start < WAIT_SECONDS:
        time.sleep(20)
        status, body = call(f"/progress/{snap}")
        state = json.loads(body).get("status") if status == 200 else f"HTTP {status}"
        if state == "ready":
            break
        if state in ("failed", "canceled"):
            print(f"brightdata snapshot {snap}: {state}")
            return None
    else:
        print(f"brightdata snapshot {snap}: not ready after {WAIT_SECONDS // 60} minutes; skipped")
        return None
    status, body = call(f"/snapshot/{snap}", params={"format": "json"})
    if status != 200:
        print(f"brightdata download: HTTP {status} {body[:300]!r}")
        return None
    return json.loads(body)


def main():
    if not os.environ.get("BRIGHTDATA_API_KEY"):
        print("brightdata: no BRIGHTDATA_API_KEY, skipped")
        return
    now = int(time.time())
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = json.load(open(USAGE, encoding="utf-8")) if os.path.exists(USAGE) else {}
    left = MONTHLY - usage.get(month, 0)
    saved = json.load(open(FILE, encoding="utf-8"))
    read_until = saved.setdefault("readUntil", {})
    users = pick(json.load(open(ACCOUNTS_FILE, encoding="utf-8")), read_until, now)[:max(0, left // POSTS)]
    if not users:
        print(f"brightdata: nothing to do ({usage.get(month, 0)} of {MONTHLY} records used in {month})")
        return
    print(f"brightdata: {len(users)} accounts: {', '.join(users)}")
    records = collect(users)
    if records is None:
        return
    usage[month] = usage.get(month, 0) + len(records)
    by_id = {t["id"]: t for t in saved.get("tweets", [])}
    added = 0
    by_user = {u.lower(): u for u in users}
    errors = sum(1 for rec in records if rec.get("error"))
    if records:
        sample = records[0]
        print(f"brightdata: {errors} error records; first record fields: {sorted(sample)}; "
              f"user_posted={sample.get('user_posted')!r} url={sample.get('url')!r} parent={sample.get('parent_post_details')!r}")
    for rec in records:
        user = owner(rec, by_user)
        entry = shape(rec, user) if user else None
        if not entry:
            continue
        read_until[user] = max(read_until.get(user, 0), entry["time"])
        if entry["id"] in by_id or not maybe_repo(entry):
            continue
        by_id[entry["id"]] = entry
        added += 1
    saved["tweets"] = sorted((t for t in by_id.values() if t["time"] >= now - KEEP_SECONDS), key=lambda t: t["time"], reverse=True)
    saved["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    json.dump(saved, open(FILE, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(usage, open(USAGE, "w", encoding="utf-8"), indent=1)
    print(f"brightdata: {len(records)} records, +{added} posts; {usage[month]} of {MONTHLY} records used in {month}")


def selftest():
    rec = {"id": "9", "user_posted": "Bob", "date_posted": "2026-03-31T23:43:21.000Z", "description": "see owner/repo",
           "external_url": "https://github.com/a/b", "likes": 3, "quoted_post": None, "parent_post_details": None}
    e = shape(rec, "bob")
    assert e == {"id": "9", "user": "bob", "time": 1775000601, "text": "see owner/repo", "urls": ["https://github.com/a/b"], "likes": 3}, e
    assert "conv" not in shape({**rec, "parent_post_details": {"post_id": "1", "profile_name": "someone"}}, "bob")
    assert "conv" not in shape({**rec, "parent_post_details": {"post_id": "9", "profile_name": "bob"}}, "bob")
    assert shape({**rec, "parent_post_details": {"post_id": "1", "profile_name": "BOB"}}, "bob")["conv"] == "1"
    assert shape({"error": "x"}, "bob") is None
    users = {"bob": "Bob"}
    assert owner({"user_posted": "@BOB"}, users) == "Bob"
    assert owner({"user_posted": "Bob Smith", "url": "https://x.com/bob/status/9"}, users) == "Bob"
    assert owner({"url": "https://x.com/eve/status/9"}, users) is None
    assert pick(["a", "b", "c"], {"a": 100, "b": 0, "c": 99_999}, 100_000) == ["b", "a"]
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
