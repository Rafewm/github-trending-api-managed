"""Adds accounts newly followed by FOLLOWING_OF (default dark_rape) to data/twitter/accounts.json, with their ids.

X lists follows newest first, so the script reads the following list from the top and stops at the first account
already listed: only follows newer than every listed account are added. Older follows that were left out on purpose
(everything below @_halshin in the first export) never come back. Protected accounts are skipped.

Runs every 4 hours from .github/workflows/twitter_following.yml with twscrape; X refuses the cookie session from
GitHub's runners most of the time, and one success a day is enough. The owner's id is cached in
data/twitter/following.json, so a run needs only the following-list request.

Env:  TW_AUTH_TOKEN, TW_CT0 (the X session cookies), FOLLOWING_OF (default dark_rape), FOLLOWING_LIMIT (default 100).
Usage: python script/twitter_following.py            # one check
       python script/twitter_following.py --selftest # offline checks
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from twitter_twscrape import ACCOUNTS, DIR, IDS  # noqa: E402

STATE = os.path.join(DIR, "following.json")
OWNER = os.environ.get("FOLLOWING_OF", "dark_rape")
LIMIT = int(os.environ.get("FOLLOWING_LIMIT", "100"))


def new_follows(follows: list, listed: list) -> list:
    """The follows above the first listed account (newest first), skipping protected ones; follows are (name, id, protected)."""
    known = {u.lower() for u in listed}
    out = []
    for name, uid, protected in follows:
        if name.lower() in known:
            break
        if not protected:
            out.append((name, uid))
    return out


async def main():
    from contextlib import aclosing
    from twscrape import API

    state = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    accounts = json.load(open(ACCOUNTS, encoding="utf-8"))
    ids = json.load(open(IDS, encoding="utf-8")) if os.path.exists(IDS) else {}
    api = API(os.path.join(DIR, "twscrape_accounts.db"))
    await api.pool.add_account("cookie_user", "x", "x@x.x", "x",
                               cookies=f"auth_token={os.environ['TW_AUTH_TOKEN']}; ct0={os.environ['TW_CT0']}")
    await api.pool.set_active("cookie_user", True)
    try:
        if state.get("user") != OWNER or not state.get("id"):
            user = await api.user_by_login(OWNER)
            if not user:
                print(f"following: @{OWNER} not found")
                return
            state = {"user": OWNER, "id": str(user.id)}
        follows = []
        known = {u.lower() for u in accounts}
        # Closed when it stops early, so twscrape frees the X account (see read_since in twitter_twscrape.py).
        async with aclosing(api.following(int(state["id"]), limit=LIMIT)) as stream:
            async for u in stream:
                follows.append((u.username, str(u.id), bool(getattr(u, "protected", False))))
                if u.username.lower() in known:
                    break
    except Exception as ex:
        print(f"following: error {type(ex).__name__}: {ex}")
        return
    added = new_follows(follows, accounts)
    for name, uid in added:
        accounts.append(name)
        ids[name] = uid
    state["checked"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    json.dump(state, open(STATE, "w", encoding="utf-8"), indent=1)
    if added:
        json.dump(accounts, open(ACCOUNTS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        json.dump(ids, open(IDS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"following: read {len(follows)} follows of @{OWNER}; added {len(added)}: {', '.join(n for n, _ in added) or '-'}")


def selftest():
    follows = [("new1", "1", False), ("Secret", "2", True), ("new2", "3", False), ("Known", "4", False), ("older", "5", False)]
    assert new_follows(follows, ["known", "x"]) == [("new1", "1"), ("new2", "3")]
    assert new_follows([("known", "4", False)], ["Known"]) == []
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        asyncio.run(main())
