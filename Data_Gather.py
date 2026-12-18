"""
Data collection pipeline. Every step can be stopped (Ctrl+C) and started again
without losing progress or wasting API calls.

    python Data_Gather.py players                 # 1. sample ~200 players from every division, Iron IV -> Challenger
    python Data_Gather.py mark-stale              #    (once) skip the old June match IDs that have no tier
    python Data_Gather.py ids                     # 2. new match IDs from the 5,000 players checked longest ago
                                                  #    (round-robin: run nightly and it cycles through everyone)
    python Data_Gather.py matches     # 3. download + parse queued matches (and their timelines)
    python Data_Gather.py timelines   #    timelines for matches stored before timelines were collected
    python Data_Gather.py ladder-sizes            # (monthly) count players in every division, to weight
                                                  #    "All ranks" stats by the real ladder (~600 calls)
    python Data_Gather.py backfill-frames --limit 3000  # re-download timelines of stored matches (newest first)
                                                  #    to keep the full timeline + per-minute snapshots
    python Data_Gather.py status                  # progress per tier
    python Data_Gather.py items                   # item list from Data Dragon -> items table (no API key)
    python Data_Gather.py backfill-damage         # damage columns for stored matches, from raw JSON (no API)

Options: players --per-division 1000 | ids --days 14 --per-player 20 | matches --limit N --no-raw --no-timelines

Why many players with few games each: a player whose history we download appears in every
one of those games, so a seed who one-tricks a champion used to supply up to half of that
champion's games. 20 games from 5x as many players costs the same API calls but spreads
the data across far more people. (export_site.py also caps each player's influence.)

In PyCharm, put the step and options (e.g. `matches --limit 3000`) in the
Run Configuration's "Parameters" field.

Rate limits are handled by riot_client.RiotClient. Leave it to the client and
don't add sleeps here.

Here is a general idea of what the data pipeline looks like:
We first search through players and pick up new ones to add to our pool from each league
Then we mark any accounts that we have pulled recently as "stale" so we don't waste API calls
then we take said ids and find the players that correspond with said IDs
from players we pull match ids and then we use the match ids to get our data

"""

import argparse
import json
import sys
import time

import requests

import db
from parse import parse_match, parse_timeline, parse_frames
from riot_client import RiotClient, RiotAuthError

LEAGUE_FILES = {"CHALLENGER": "challengerleagues.json",
                "GRANDMASTER": "grandmasterleagues.json",
                "MASTER": "masterleagues.json"}
LOWER_TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD", "DIAMOND"]
PAGE_SIZE = 205   # players per page from the league entries endpoint


# ----------------------------------------------------------------- champions
def update_champions(conn):
    """Champion id -> display name from Data Dragon (Riot's static data; no API key or rate limit)."""
    try:
        version = requests.get("https://ddragon.leagueoflegends.com/api/versions.json", timeout=10).json()[0]
        data = requests.get(f"https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json",
                            timeout=10).json()["data"]
        print(f"champions: {db.save_champions(conn, data)} (Data Dragon {version})")
    except requests.RequestException as e:
        print(f"couldn't reach Data Dragon ({e}); views will use API champion names")


def update_items(conn):
    """Item list from Data Dragon (Riot's static data; no API key or rate limit)."""
    try:
        version = requests.get("https://ddragon.leagueoflegends.com/api/versions.json", timeout=10).json()[0]
        data = requests.get(f"https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/item.json",
                            timeout=10).json()["data"]
        total, completed, boots = db.save_items(conn, data, version)
        print(f"items: {total} on Summoner's Rift ({completed} completed, {boots} boots) - Data Dragon {version}")
    except requests.RequestException as e:
        print(f"couldn't reach Data Dragon ({e})")


# ------------------------------------------------------------------ step 1
def collect_players(client, conn, per_division=1000):
    """
    Iron IV through Diamond I: downloads enough pages to have per_division players,
    then marks a random per_division of them as 'sampled'.
    Master/GM/Challenger: downloads each ladder (and saves the JSON file as before),
    then samples per_division players from each.
    About 5 pages (calls) per division at 1,000 players, ~150 API calls in total.
    """
    update_champions(conn)

    for tier in LOWER_TIERS:
        for division in ["IV", "III", "II", "I"]:
            got, page = 0, 1
            while got < per_division:
                entries = client.get_league_entries(tier, division, page=page)
                if not entries:
                    break
                got += db.upsert_players(conn, entries, tier)
                if len(entries) < PAGE_SIZE:
                    break
                page += 1
            n = db.sample_players(conn, tier, division, per_division)
            print(f"{tier:<11} {division:<3} {got:>5} players downloaded, {n} sampled")

    for tier in db.APEX_TIERS:
        ladder = client.get_league(tier.lower())
        with open(LEAGUE_FILES[tier], "w") as f:
            json.dump(ladder, f, indent=4)
        got = db.upsert_players(conn, ladder.get("entries", []), tier)
        n = db.sample_players(conn, tier, "I", per_division)
        print(f"{tier:<11} {'I':<3} {got:>5} players downloaded, {n} sampled")


# ------------------------------------------------------------------ step 2
def query_match_ids(client, conn, players=5000, days=14, count=20, rank_refresh_days=30):
    """
    Round-robin refresh of the player pool. Each run takes the `players` sampled players
    whose IDs were checked longest ago (never-checked first) and asks Riot only for games
    played SINCE that player's last check (at most `days` back), up to `count` per player.
    No overlap with earlier runs, so no wasted calls. 5,000 players is about 1.7 hours on
    a dev key; run it nightly and the whole pool (~30,000) is revisited about every 6 nights.

    Ranks go stale as players climb and fall, so a player whose rank was last checked over
    `rank_refresh_days` ago gets one extra call to look it up first. Their new games are
    then labeled with their current tier (about +20% calls on a typical night).
    """
    pool = db.players_to_refresh(conn, players)
    now = int(time.time())
    print(f"{len(pool)} players to check (least recently checked first)")
    total = 0
    refreshed = moved = 0
    for i, (puuid, tier, division, last, rank_checked) in enumerate(pool, 1):
        if not rank_checked or rank_checked < now - rank_refresh_days * 86400:
            solo = db.update_player_rank(conn, puuid, client.get_league_by_puuid(puuid))
            refreshed += 1
            if solo and (solo.get("tier"), solo.get("rank")) != (tier, division):
                moved += 1
                tier, division = solo.get("tier"), solo.get("rank")
        start_time = max(last or 0, now - days * 86400)
        ids = client.get_match_ids(puuid, count=count, queue=420, start_time=start_time)
        total += db.enqueue_match_ids(conn, ids, puuid, tier, division)
        db.mark_ids_fetched(conn, puuid)
        conn.commit()
        if i % 100 == 0 or i == len(pool):
            print(f"  {i}/{len(pool)} players, {total} new matches queued, "
                  f"{refreshed} ranks refreshed ({moved} changed)")


def measure_ladder(client, conn):
    """
    Counts the players in every division of the real ladder, so export_site.py can weight
    "All ranks" by real population (there are far more Silver players than Diamond).
    Finds each division's last page by doubling, then binary search: about 20 calls per
    division, ~600 in total. Re-run monthly.
    """
    def page_len(tier, division, page):
        return len(client.get_league_entries(tier, division, page=page))

    for tier in LOWER_TIERS:
        for division in ["IV", "III", "II", "I"]:
            hi = 1
            while page_len(tier, division, hi) == PAGE_SIZE:     # double until a short/empty page
                hi *= 2
            lo = hi // 2 if hi > 1 else 1                         # lo is full (or 1), hi is not full
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if page_len(tier, division, mid) == PAGE_SIZE:
                    lo = mid
                else:
                    hi = mid
            last = page_len(tier, division, hi)
            n = (hi - 1) * PAGE_SIZE + last
            db.save_ladder_size(conn, tier, division, n)
            print(f"{tier:<11} {division:<3} ~{n:>8,} players")
    for tier in db.APEX_TIERS:
        n = len(client.get_league(tier.lower()).get("entries", []))
        db.save_ladder_size(conn, tier, "I", n)
        print(f"{tier:<11} {'I':<3} ~{n:>8,} players")


def import_match_id_file(conn, path="matchID.txt"):
    """Loads an old matchID.txt into the queue (no tier). Mostly kept for reference."""
    with open(path) as f:
        added = db.enqueue_match_ids(conn, f)
    conn.commit()
    print(f"queued {added} new match IDs from {path}")


# ------------------------------------------------------------------ step 3
def fetch_timeline(client, conn, match_id, keep_raw=True):
    """
    One timeline call. Stores purchase order, sales and skill order (builds), per-minute
    snapshots (frames), and, with keep_raw, the whole timeline compressed (~85 KB), so
    nothing in it is thrown away.
    """
    tl = client.get_timeline(match_id)
    db.save_timeline(conn, match_id, parse_timeline(tl), parse_frames(tl), tl if (tl and keep_raw) else None)


def backfill_frames(client, conn, limit=None, commit_every=20):
    """
    Re-downloads timelines for stored matches from before raw timelines were kept
    (newest first, alternating tiers), so they get frames and a full raw copy too.
    1 API call per match.
    """
    todo = db.matches_needing_raw_timelines(conn, limit)
    print(f"{len(todo)} matches to re-download timelines for")
    for i, match_id in enumerate(todo, 1):
        fetch_timeline(client, conn, match_id)
        if i % commit_every == 0:
            conn.commit()
        if i % 100 == 0:
            print(f"  {i}/{len(todo)} timelines ({client.request_count} requests this run)")
    conn.commit()
    print(f"finished {len(todo)} timelines")


def fetch_matches(client, conn, limit=None, keep_raw=True, timelines=True, commit_every=20):
    """
    Downloads queued matches (taking turns across tiers), parses them, and stores
    the rows with the seed player's tier. keep_raw=True also saves the compressed
    full JSON (~5-12 KB per match) so new fields can be parsed later without the API.
    timelines=True also fetches each real game's timeline (build order): one extra
    API call per match, so about half as many matches per hour. Remakes are skipped.
    """
    pending = db.pending_matches(conn, limit)
    print(f"{len(pending)} matches to download")
    done = 0
    for match_id, tier, division in pending:
        raw = client.get_match(match_id)
        parsed = parse_match(raw) if raw else None
        if parsed is None:
            db.set_match_status(conn, match_id, "missing")
        else:
            db.save_parsed_match(conn, parsed, raw if keep_raw else None, tier, division)
            db.set_match_status(conn, match_id, "done")
            m = parsed["match"]
            if timelines and not m["is_remake"] and m["queue_id"] == 420:
                fetch_timeline(client, conn, match_id, keep_raw)
        done += 1
        if done % commit_every == 0:
            conn.commit()
        if done % 100 == 0:
            print(f"  {done}/{len(pending)} matches ({client.request_count} requests this run)")
    conn.commit()
    filled = db.backfill_match_tiers(conn)
    print(f"finished {done} matches" + (f"; filled in tier for {filled} older matches" if filled else ""))


def backfill_timelines(client, conn, limit=None, commit_every=20):
    """Timelines for matches that were stored before timeline collection existed."""
    todo = db.matches_needing_timelines(conn, limit)
    print(f"{len(todo)} matches need a timeline")
    for i, match_id in enumerate(todo, 1):
        fetch_timeline(client, conn, match_id)
        if i % commit_every == 0:
            conn.commit()
        if i % 100 == 0:
            print(f"  {i}/{len(todo)} timelines ({client.request_count} requests this run)")
    conn.commit()
    print(f"finished {len(todo)} timelines")


def status(conn):
    print(f"match queue: {db.queue_summary(conn)}")
    rows = conn.execute("SELECT * FROM v_collection_progress").fetchall()
    print(f"\n{'tier':<12}{'sampled':>9}{'ids done':>10}{'pending':>10}{'games':>8}{'timelines':>11}")
    for r in rows:
        print(f"{r['tier']:<12}{r['sampled_players']:>9}{r['players_done']:>10}"
              f"{r['matches_pending']:>10}{r['solo_games_stored']:>8}{r['with_timeline']:>11}")
    raw = conn.execute("SELECT COUNT(*) FROM raw_timelines").fetchone()[0]
    arch = conn.execute("SELECT method, COUNT(*) FROM unorganized GROUP BY method").fetchall()
    sizes = conn.execute("SELECT COUNT(*), MAX(measured_at) FROM ladder_sizes").fetchone()
    oldest = conn.execute("SELECT MIN(ids_fetched_at), MAX(ids_fetched_at) FROM players WHERE sampled = 1").fetchone()
    print(f"\nfull timelines kept (raw + per-minute frames): {raw}")
    print(f"unorganized archive: {dict((r[0], r[1]) for r in arch) or 'empty'}")
    print("ladder sizes: " + (f"{sizes[0]} divisions, measured {time.strftime('%Y-%m-%d', time.localtime(sizes[1]))}"
                              if sizes[0] else "never measured (run `ladder-sizes`)"))
    if oldest[0]:
        print(f"player pool: oldest check {time.strftime('%Y-%m-%d', time.localtime(oldest[0]))}, "
              f"newest {time.strftime('%Y-%m-%d', time.localtime(oldest[1]))}")


# -------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description="League data collection")
    ap.add_argument("step", choices=["players", "mark-stale", "ids", "matches", "status",
                                     "champions", "items", "backfill-damage", "timelines", "backfill-frames", "ladder-sizes",
                                     "import-ids"])
    ap.add_argument("--per-division", type=int, default=1000, help="players sampled per division (players step)")
    ap.add_argument("--per-player", type=int, default=20,
                    help="ids step: most recent match IDs taken from each player (fewer = more variety)")
    ap.add_argument("--players", type=int, default=5000,
                    help="ids step: how many players to check this run (least recently checked first)")
    ap.add_argument("--days", type=int, default=14,
                    help="ids step: never look back further than N days (for players never checked)")
    ap.add_argument("--limit", type=int, default=None, help="max matches to download this run")
    ap.add_argument("--no-raw", action="store_true", help="don't keep compressed raw match JSON")
    ap.add_argument("--no-timelines", action="store_true",
                    help="matches step: skip timelines (twice as many matches per hour, but no build order)")
    ap.add_argument("--db", default="league.db")
    args = ap.parse_args(argv)

    conn = db.connect(args.db)
    try:
        if args.step == "status":
            status(conn)
        elif args.step == "mark-stale":
            print(f"marked {db.mark_unseeded_stale(conn)} old match IDs as 'stale' (kept, but skipped)")
        elif args.step == "champions":
            update_champions(conn)
        elif args.step == "items":
            update_items(conn)
        elif args.step == "backfill-damage":
            print(f"backfilled damage for {db.backfill_damage(conn)} matches")
        elif args.step == "import-ids":
            import_match_id_file(conn)
        else:
            client = RiotClient()
            # Keep every response we get (ladder pages, match-ID lists, rank lookups) in the
            # `unorganized` table, for later use. Identical responses are stored once.
            client.on_response = lambda m, p, prm, data: db.archive_response(conn, m, p, prm, data)
            if args.step == "players":
                collect_players(client, conn, args.per_division)
            elif args.step == "ids":
                query_match_ids(client, conn, players=args.players, days=args.days, count=args.per_player)
            elif args.step == "matches":
                fetch_matches(client, conn, limit=args.limit, keep_raw=not args.no_raw,
                              timelines=not args.no_timelines)
            elif args.step == "timelines":
                backfill_timelines(client, conn, limit=args.limit)
            elif args.step == "backfill-frames":
                backfill_frames(client, conn, limit=args.limit)
            elif args.step == "ladder-sizes":
                measure_ladder(client, conn)
    except RiotAuthError as e:
        print(f"API key rejected ({e.status}). Dev keys expire every 24h - "
              f"get a new one at developer.riotgames.com and put it in api_key.txt.")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nstopped - progress saved, run the same step again to continue")
    finally:
        conn.commit()
        conn.close()


if __name__ == "__main__":
    main()


# Notes
"""PUUIDs are encrypted per Riot developer project: they keep working when you regenerate your dev key,
but a different project (e.g. a separate production app) gets different PUUIDs.

Match tier = the tier of the player whose history the match came from. Looking up all 10 players'
ranks would cost 10x the API calls, and matchmaking keeps lobbies close in rank."""
