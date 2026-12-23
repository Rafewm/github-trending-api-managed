"""Third backup X collector, through Apify's Tweet Scraper (apidojo/tweet-scraper), run after twscrape, Bright Data and
Octoparse for accounts still not read for AP_STALE_HOURS.

One search per run, "(from:a OR from:b ...) since:<date>" sorted Latest, for the AP_ACCOUNTS accounts read longest ago
(the actor wants at least 50 results per query, so accounts are searched together), at most AP_ITEMS results. Keeps
posts newer than each account's last read that may name a repo, as twitter_twscrape.py does; links come from any
expanded URL in the result and from the t.co links in the text. Results are counted per month in
data/twitter/apify_usage.json and the run stops before AP_MONTHLY ($0.40 per 1,000 results).

Env:  APIFY_TOKEN (GitHub secret; without it the script does nothing).
      AP_ACCOUNTS (10), AP_ITEMS (200), AP_DAYS (3), AP_STALE_HOURS (6), AP_MONTHLY (10000).
Usage: python script/twitter_apify.py            # one run
       python script/twitter_apify.py --selftest # offline checks
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from twitter_octoparse import STATUS_URL, TCO, expand  # noqa: E402
from twitter_twscrape import DIR, FILE, KEEP_SECONDS, maybe_repo  # noqa: E402

API = "https://api.apify.com/v2"
ACTOR = "apidojo~tweet-scraper"
USAGE = os.path.join(DIR, "apify_usage.json")
ACCOUNTS_FILE = os.path.join(DIR, "accounts.json")
ACCOUNTS = int(os.environ.get("AP_ACCOUNTS", "10"))
ITEMS = int(os.environ.get("AP_ITEMS", "200"))
DAYS = int(os.environ.get("AP_DAYS", "3"))
STALE = float(os.environ.get("AP_STALE_HOURS", "6")) * 3600
MONTHLY = int(os.environ.get("AP_MONTHLY", "10000"))
WAIT_SECONDS = 20 * 60
EXPANDED = re.compile(r'"(?:expanded_url|expandedUrl)"\s*:\s*"([^"]+)"')


def call(path, body=None):
    req = urllib.request.Request(f"{API}{path}", data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": f"Bearer {os.environ['APIFY_TOKEN']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as rep:
            return rep.status, json.loads(rep.read() or b"null")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body or b"null")
        except ValueError:
            return e.code, {"raw": body[:300].decode("utf-8", "replace")}


def shape(item: dict, user: str, cache: dict) -> dict | None:
    """An actor result -> the stored entry (same fields as twitter_twscrape.shape)."""
    if item.get("noResults") or not str(item.get("id") or "").isdigit():
        return None
    try:
        ts = int(datetime.strptime(str(item.get("createdAt")), "%a %b %d %H:%M:%S %z %Y").timestamp())
    except ValueError:
        ts = 0
    text = str(item.get("text") or item.get("fullText") or "")
    urls = list(dict.fromkeys(EXPANDED.findall(json.dumps(item))))
    urls += [expand(u, cache) for u in TCO.findall(text) if u not in urls]
    return {"id": str(item["id"]), "user": user, "time": ts, "text": text, "urls": urls, "likes": int(item.get("likeCount") or 0)}


def owner(item: dict, by_user: dict) -> str | None:
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    m = STATUS_URL.search(str(item.get("url") or item.get("twitterUrl") or ""))
    return by_user.get(str(author.get("userName") or (m.group(1) if m else "")).lower())


def run(users: list) -> list | None:
    since = (datetime.now(timezone.utc).date() - timedelta(days=DAYS)).isoformat()
    query = f"({' OR '.join(f'from:{u}' for u in users)}) since:{since}"
    status, answer = call(f"/acts/{ACTOR}/runs", {"searchTerms": [query], "sort": "Latest", "maxItems": ITEMS})
    data = (answer or {}).get("data") or {}
    if status not in (200, 201) or not data.get("id"):
        print(f"apify start: HTTP {status} {json.dumps((answer or {}).get('error') or answer)[:400]}")
        return None
    run_id, dataset = data["id"], data.get("defaultDatasetId")
    start = time.time()
    while time.time() - start < WAIT_SECONDS:
        time.sleep(20)
        status, answer = call(f"/actor-runs/{run_id}")
        state = ((answer or {}).get("data") or {}).get("status")
        if state in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break
    else:
        print(f"apify run {run_id}: not finished after {WAIT_SECONDS // 60} minutes; skipped")
        return None
    status, items = call(f"/datasets/{dataset}/items?clean=true&format=json")
    print(f"apify run {run_id}: {state}, {len(items) if isinstance(items, list) else 0} results")
    if state != "SUCCEEDED" and not (isinstance(items, list) and items):
        return None
    return items if isinstance(items, list) else []


def main():
    if not os.environ.get("APIFY_TOKEN"):
        print("apify: no APIFY_TOKEN, skipped")
        return
    now = int(time.time())
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = json.load(open(USAGE, encoding="utf-8")) if os.path.exists(USAGE) else {}
    if usage.get(month, 0) + ITEMS > MONTHLY:
        print(f"apify: {usage.get(month, 0)} of {MONTHLY} results used in {month}; skipped")
        return
    saved = json.load(open(FILE, encoding="utf-8"))
    read_until = saved.setdefault("readUntil", {})
    accounts = json.load(open(ACCOUNTS_FILE, encoding="utf-8"))
    users = [u for u in sorted(accounts, key=lambda u: read_until.get(u, 0)) if now - read_until.get(u, 0) > STALE][:ACCOUNTS]
    if not users:
        print("apify: every account read recently")
        return
    print(f"apify: {len(users)} accounts: {', '.join(users)}")
    items = run(users)
    if items is None:
        return
    usage[month] = usage.get(month, 0) + len(items)
    by_user = {u.lower(): u for u in users}
    by_id = {t["id"]: t for t in saved.get("tweets", [])}
    cache, added = {}, 0
    for item in items:
        user = owner(item, by_user)
        entry = shape(item, user, cache) if user else None
        if not entry:
            continue
        until = read_until.get(user, 0)
        read_until[user] = max(until, entry["time"])
        if entry["id"] in by_id or entry["time"] <= until or not maybe_repo(entry):
            continue
        by_id[entry["id"]] = entry
        added += 1
    saved["tweets"] = sorted((t for t in by_id.values() if t["time"] >= now - KEEP_SECONDS), key=lambda t: t["time"], reverse=True)
    saved["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    json.dump(saved, open(FILE, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(usage, open(USAGE, "w", encoding="utf-8"), indent=1)
    print(f"apify: {len(items)} results, +{added} posts; {usage[month]} of {MONTHLY} results used in {month}")


def selftest():
    item = {"id": "1728108619189874825", "text": "new repo", "createdAt": "Fri Nov 24 17:49:36 +0000 2023", "likeCount": 5,
            "author": {"userName": "Elon"}, "entities": {"urls": [{"expanded_url": "https://github.com/a/b"}]}}
    e = shape(item, "elon", {})
    assert e == {"id": "1728108619189874825", "user": "elon", "time": 1700848176, "text": "new repo",
                 "urls": ["https://github.com/a/b"], "likes": 5}, e
    assert owner(item, {"elon": "elon"}) == "elon"
    assert owner({"url": "https://x.com/Bob/status/1"}, {"bob": "Bob"}) == "Bob"
    assert shape({"noResults": True}, "x", {}) is None
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
