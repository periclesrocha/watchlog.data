#!/usr/bin/env python3
"""Join the watch history with IMDb's public datasets and write the files the page reads.

    python scripts/build_dashboard.py                 # downloads IMDb data into .imdb-cache/
    python scripts/build_dashboard.py --imdb-dir DIR  # use title.*.tsv.gz already in DIR

Reads  data/watch_history.csv, data/shows.csv, data/my_ratings.csv, data/recommendations.csv,
       data/also_watched.csv (titles seen outside the synced history, without dates)
       data/quiz_answers.csv (answers from the page's "Have I seen it?" section)
       data/not_interested.csv (recommendations dismissed on the page)
       data/finished_shows.csv (shows finished outside the synced history)
Writes data/dashboard.json  (plays, shows, movies, recommendations, pick-up-where-you-left-off)
       data/episodes.json   (every episode of every show you watched, with its IMDb rating)
       data/quiz.json       (popular IMDb titles not watched or answered yet, for the quiz;
                             recent releases mixed in; series come with their seasons)
       data/search/         (not committed; published with the site) titles.json, every movie
                             and series with enough IMDb votes for the page's search, and
                             seasons/NN.json, the seasons of each series, split by the last two
                             digits of its ID

IMDb data: https://developer.imdb.com/non-commercial-datasets/ (personal, non-commercial use).
Only the standard library is needed.
"""
import argparse
import collections
import csv
import gzip
import json
import math
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
IMDB_BASE = "https://datasets.imdbws.com/"
FILES = ["title.ratings.tsv.gz", "title.episode.tsv.gz", "title.basics.tsv.gz"]
SHOW_TYPES = {"tvSeries", "tvMiniSeries"}
QUIZ_MIN_VOTES_MOVIE = 100_000
QUIZ_MIN_VOTES_SHOW = 50_000
QUIZ_POOL_MOVIES = 800
QUIZ_POOL_SHOWS = 400
QUIZ_ANSWERS = ("seen", "not_seen", "maybe")
QUIZ_RECENT_YEARS = 2                 # "recent" = released this year or in the two before
QUIZ_RECENT_MIN_VOTES_MOVIE = 10_000
QUIZ_RECENT_MIN_VOTES_SHOW = 3_000
QUIZ_POOL_RECENT_MOVIES = 400
QUIZ_POOL_RECENT_SHOWS = 200
SEARCH_MIN_VOTES = 1_000              # titles in the page's search...
SEARCH_RECENT_MIN_VOTES = 100         # ...or this many, if released this year or last
SEARCH_TYPES = {"movie": "m", "tvMovie": "m", "tvSeries": "s", "tvMiniSeries": "s"}
# Recommendations by genre: the hand-picked list first, then the best-rated titles on IMDb that
# aren't watched yet, at least REC_PER_GENRE shows and REC_PER_GENRE movies per genre where IMDb
# has that many (fewer-voted titles are let in, tier by tier, until it does).
REC_GENRES = ["Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama",
              "Fantasy", "History", "Horror", "Music", "Mystery", "Romance", "Sci-Fi", "Sport", "Thriller",
              "War", "Western"]
REC_PER_GENRE = 25
REC_MIN_RATING = 7.0
REC_VOTE_TIERS = {"movie": [50_000, 20_000, 8_000], "show": [20_000, 8_000, 3_000]}
REC_SKIP_GENRES = {"Family", "Reality-TV", "Talk-Show", "Game-Show", "News", "Adult", "Short"}   # kids' and unscripted TV
MOVIE_TYPES = {"movie", "tvMovie", "video", "tvSpecial"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(imdb_dir: Path):
    imdb_dir.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        dest = imdb_dir / name
        if dest.exists() and dest.stat().st_size > 0:
            continue
        log(f"Downloading {name} ...")
        req = urllib.request.Request(IMDB_BASE + name, headers={"User-Agent": "watchlog.data"})
        with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)


def tsv(path: Path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            yield dict(zip(header, line.rstrip("\n").split("\t")))


def nn(v):
    """IMDb uses \\N for missing values."""
    return None if v in ("\\N", "", None) else v


def to_int(v):
    v = nn(v)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def norm(title: str) -> str:
    t = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    t = t.casefold().replace("&", "and")
    return re.sub(r"[^a-z0-9]+", "", t)


def read_csv(name):
    p = DATA / name
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--imdb-dir", type=Path, default=ROOT / ".imdb-cache")
    args = ap.parse_args()
    fetch(args.imdb_dir)

    plays = read_csv("watch_history.csv")
    shows_csv = read_csv("shows.csv")
    my_ratings = read_csv("my_ratings.csv")
    recs_csv = read_csv("recommendations.csv")
    also_csv = read_csv("also_watched.csv")
    quiz_csv = read_csv("quiz_answers.csv")
    # Recommendations marked "Not interested" on the page (the latest row per title wins, and an
    # "undo" puts the title back). They stay in the data, flagged, and the page hides them.
    not_interested = {r["imdb_id"]: r.get("answer") for r in read_csv("not_interested.csv") if nn(r.get("imdb_id"))}
    not_interested = {t for t, a in not_interested.items() if a == "not_interested"}
    finished = {r["imdb_id"] for r in read_csv("finished_shows.csv") if nn(r.get("imdb_id"))}
    finished_titles = {norm(r["title"]) for r in read_csv("finished_shows.csv")}
    if not plays:
        sys.exit("data/watch_history.csv is empty or missing")

    show_ids = {s["imdb_id"] for s in shows_csv if s["imdb_id"]}
    show_ids |= {p["show_imdb_id"] for p in plays if p["show_imdb_id"]}
    movie_ids = {p["imdb_id"] for p in plays if p["type"] == "movie" and p["imdb_id"]}

    # Answers from the page's "Have I seen it?" section. Movies and whole series have no season;
    # series are answered season by season. The latest answer per (title, season) wins, and an
    # "undo" from the page withdraws the answer before it. "seen" carries 1-5 stars (Goodreads
    # style); "maybe" (don't remember) is neither seen nor unseen, it just isn't asked again.
    quiz_latest = {}
    for r in quiz_csv:
        # A page opened before seasons and stars existed writes 6 columns (imdb_id, title, year,
        # type, answer, answered_at); under the newer header they land one column early.
        if r.get("season") in QUIZ_ANSWERS + ("undo",) and not nn(r.get("answered_at")):
            r = {**r, "season": "", "answer": r["season"], "stars": "", "answered_at": r.get("answer") or ""}
        if nn(r.get("imdb_id")):
            quiz_latest[(r["imdb_id"], to_int(r.get("season")))] = r
    quiz_latest = {k: v for k, v in quiz_latest.items() if v.get("answer") in QUIZ_ANSWERS}
    quiz_answered = collections.defaultdict(set)            # title -> answered seasons (None = all of it)
    quiz_seen = {}                                          # title -> what was marked seen, and the stars
    for (t, season), r in quiz_latest.items():
        quiz_answered[t].add(season)
        if r["answer"] != "seen":
            continue
        e = quiz_seen.setdefault(t, {"row": r, "all": False, "seasons": set(), "stars": [], "at": ""})
        if season is None:
            e["all"] = True
        else:
            e["seasons"].add(season)
        if to_int(r.get("stars")):
            e["stars"].append(int(r["stars"]))
        e["at"] = max(e["at"], r.get("answered_at") or "")
    # Series seen outside the synced history: their episodes give an estimated watch time.
    seen_show_ids = {r["imdb_id"] for r in also_csv if nn(r.get("imdb_id")) and r.get("type") == "show"}
    seen_show_ids |= {t for t, e in quiz_seen.items() if e["row"].get("type") == "show"}
    seen_show_eps = collections.defaultdict(lambda: collections.defaultdict(list))   # show -> season -> [ep]

    # ---- 1. ratings ----
    log("Reading title.ratings ...")
    ratings = {}
    for row in tsv(args.imdb_dir / "title.ratings.tsv.gz"):
        ratings[row["tconst"]] = (float(row["averageRating"]), int(row["numVotes"]))
    this_year = datetime.now(timezone.utc).year

    # ---- 2. every episode of every show watched, and the seasons of every series ----
    # Per season of any series with enough votes to be searchable: aired episodes (episodes
    # with an IMDb rating), their average rating, and the first episode (for the season's year).
    log("Reading title.episode ...")
    episodes_by_show = collections.defaultdict(list)       # show tconst -> [(tconst, season, ep)]
    ep_lookup = {}                                          # (show, season, ep) -> tconst
    season_stats = {}                                       # (show, season) -> [aired, rating sum, first ep #, first ep]
    for row in tsv(args.imdb_dir / "title.episode.tsv.gz"):
        parent = row["parentTconst"]
        s, e = to_int(row["seasonNumber"]), to_int(row["episodeNumber"])
        if (s or 0) > 0 and ratings.get(parent, (0, 0))[1] >= SEARCH_RECENT_MIN_VOTES:
            st = season_stats.get((parent, s))
            if st is None:
                st = season_stats[(parent, s)] = [0, 0.0, 1 << 30, row["tconst"]]
            r = ratings.get(row["tconst"])
            if r:
                st[0] += 1
                st[1] += r[0]
            if e is not None and e < st[2]:
                st[2], st[3] = e, row["tconst"]
        if parent in show_ids:
            episodes_by_show[parent].append((row["tconst"], s, e))
            if s is not None and e is not None:
                ep_lookup[(parent, s, e)] = row["tconst"]
            continue
        if (s or 0) > 0 and parent in seen_show_ids:
            seen_show_eps[parent][s].append(row["tconst"])
    first_eps = {st[3] for st in season_stats.values() if st[0]}
    ep_year = {}

    # Fill in episode IDs that Trakt didn't have, by show + season + episode number.
    resolved = 0
    for p in plays:
        if p["type"] == "episode" and not p["imdb_id"] and p["show_imdb_id"]:
            t = ep_lookup.get((p["show_imdb_id"], to_int(p["season"]), to_int(p["episode"])))
            if t:
                p["imdb_id"] = t
                resolved += 1
    log(f"Resolved {resolved} missing episode IDs by season/episode number")

    all_episode_ids = {t for eps in episodes_by_show.values() for t, _, _ in eps}
    all_episode_ids |= {p["imdb_id"] for p in plays if p["type"] == "episode" and p["imdb_id"]}

    # ---- 3. titles, genres, runtimes; candidates for recommendations ----
    rec_keys = {}
    for r in recs_csv + also_csv:
        if not nn(r.get("imdb_id")):
            rec_keys.setdefault(norm(r["title"]), []).append(r)
    rec_candidates = collections.defaultdict(list)
    also_csv_ids = {r["imdb_id"] for r in also_csv if nn(r.get("imdb_id"))}
    also_ids = also_csv_ids | set(quiz_seen)
    wanted = show_ids | movie_ids | all_episode_ids | also_ids | {r["imdb_id"] for r in recs_csv if nn(r.get("imdb_id"))}
    basics = {}
    pool = {"movie": [], "show": [], "recent_movie": [], "recent_show": []}
    search = []
    rec_pool = []
    log("Reading title.basics ...")
    for row in tsv(args.imdb_dir / "title.basics.tsv.gz"):
        t = row["tconst"]
        if t in wanted:
            basics[t] = row
        if t in first_eps:
            ep_year[t] = to_int(row["startYear"])
        tt = row["titleType"]
        if row.get("isAdult") != "0" or tt not in SEARCH_TYPES:
            continue
        rating, votes = ratings.get(t, (None, 0))
        year = to_int(row["startYear"]) or 0
        recent = year >= this_year - QUIZ_RECENT_YEARS
        # Titles for the "Have I seen it?" quiz: the most-voted ever, plus recent releases.
        if tt in ("movie", "tvSeries", "tvMiniSeries"):
            kind = "movie" if tt == "movie" else "show"
            if votes >= (QUIZ_MIN_VOTES_MOVIE if kind == "movie" else QUIZ_MIN_VOTES_SHOW):
                pool[kind].append(row)
            if recent and votes >= (QUIZ_RECENT_MIN_VOTES_MOVIE if kind == "movie" else QUIZ_RECENT_MIN_VOTES_SHOW):
                pool["recent_" + kind].append(row)
        # Candidates for recommendations by genre.
        if tt in ("movie", "tvSeries", "tvMiniSeries") and rating and rating >= REC_MIN_RATING:
            kind = "movie" if tt == "movie" else "show"
            genres = (nn(row["genres"]) or "").split(",")
            if votes >= REC_VOTE_TIERS[kind][-1] and not REC_SKIP_GENRES & set(genres):
                rec_pool.append({"id": t, "title": row["primaryTitle"], "year": year or None, "type": kind,
                                 "endYear": to_int(row["endYear"]), "genres": [g for g in genres if g],
                                 "runtime": to_int(row["runtimeMinutes"]), "rating": rating, "votes": votes})
        # Titles for the page's search.
        if votes >= SEARCH_MIN_VOTES or (votes >= SEARCH_RECENT_MIN_VOTES and year >= this_year - 1):
            entry = [t, row["primaryTitle"], year or None, SEARCH_TYPES[tt], rating, votes, to_int(row["endYear"])]
            if norm(row["originalTitle"]) != norm(row["primaryTitle"]):
                entry.append(row["originalTitle"])
            search.append(entry)
        if rec_keys and row["titleType"] in SHOW_TYPES | MOVIE_TYPES:
            for k in {norm(row["primaryTitle"]), norm(row["originalTitle"])}:
                if k in rec_keys:
                    rec_candidates[k].append(row)

    def resolve(r):
        """IMDb ID for a row with title/year/type: its imdb_id, or the best title match."""
        t = nn(r.get("imdb_id"))
        if t:
            return t
        types = SHOW_TYPES if r["type"] == "show" else MOVIE_TYPES
        year = to_int(r.get("year"))
        cands = [c for c in rec_candidates.get(norm(r["title"]), []) if c["titleType"] in types]
        if year:
            close = [c for c in cands if to_int(c["startYear"]) and abs(to_int(c["startYear"]) - year) <= 1]
            cands = close or cands
        cands.sort(key=lambda c: ratings.get(c["tconst"], (0, 0))[1], reverse=True)
        if not cands:
            return None
        basics[cands[0]["tconst"]] = cands[0]
        return cands[0]["tconst"]

    def info(t):
        b = basics.get(t, {})
        rating, votes = ratings.get(t, (None, None))
        genres = nn(b.get("genres"))
        return {
            "rating": rating, "votes": votes,
            "genres": genres.split(",") if genres else [],
            "runtime": to_int(b.get("runtimeMinutes")),
            "startYear": to_int(b.get("startYear")), "endYear": to_int(b.get("endYear")),
            "imdbTitle": nn(b.get("primaryTitle")),
        }

    mine = {(r["imdb_id"] or norm(r["title"])): int(r["rating"]) for r in my_ratings}

    # ---- plays ----
    out_plays = []
    for p in plays:
        is_ep = p["type"] == "episode"
        i = info(p["imdb_id"]) if p["imdb_id"] else {"rating": None, "votes": None, "runtime": None}
        runtime = i["runtime"]
        if runtime is None:
            runtime = info(p["show_imdb_id"])["runtime"] if is_ep and p["show_imdb_id"] else None
        out_plays.append({
            "d": p["watched_at"] or None, "type": p["type"], "title": p["title"], "year": to_int(p["year"]),
            "s": to_int(p["season"]), "e": to_int(p["episode"]), "et": p["episode_title"] or None,
            "id": p["imdb_id"] or None, "sid": p["show_imdb_id"] or None,
            "r": i["rating"], "v": i["votes"], "min": runtime,
        })

    # ---- shows ----
    aired = {s["imdb_id"]: to_int(s["aired_episodes"]) for s in shows_csv if s["imdb_id"]}
    by_show = collections.defaultdict(list)
    for p in out_plays:
        if p["type"] == "episode":
            by_show[(p["title"], p["year"], p["sid"])].append(p)
    out_shows, episodes_out = [], {}
    for (title, year, sid), ps in by_show.items():
        i = info(sid) if sid else {"rating": None, "votes": None, "genres": [], "runtime": None, "startYear": None, "endYear": None}
        watched = {(p["s"], p["e"]) for p in ps}
        dates = sorted(p["d"] for p in ps if p["d"])
        ep_ratings = [p["r"] for p in ps if p["r"] is not None]
        eps = []
        if sid in episodes_by_show:
            for t, s, e in sorted(episodes_by_show[sid], key=lambda x: (x[1] if x[1] is not None else 999, x[2] if x[2] is not None else 999)):
                r, v = ratings.get(t, (None, None))
                b = basics.get(t, {})
                eps.append({"id": t, "s": s, "e": e, "title": nn(b.get("primaryTitle")), "r": r, "v": v,
                            "w": (s, e) in watched})
            episodes_out[sid] = eps
        # next unwatched episode that has aired (has a rating) after the last one you watched
        next_up = None
        if eps:
            last_watched = max(((p["s"] or 0, p["e"] or 0) for p in ps), default=(0, 0))
            for ep in eps:
                if ep["s"] and ep["s"] > 0 and ep["e"] and (ep["s"], ep["e"]) > last_watched and ep["r"] is not None:
                    next_up = {"s": ep["s"], "e": ep["e"], "title": ep["title"], "r": ep["r"]}
                    break
        aired_n = aired.get(sid) or (sum(1 for ep in eps if ep["r"] is not None and (ep["s"] or 0) > 0) or None)
        out_shows.append({
            "title": title, "year": year, "id": sid, "rating": i["rating"], "votes": i["votes"],
            "genres": i["genres"], "startYear": i["startYear"], "endYear": i["endYear"],
            "plays": len(ps), "watched": len(watched), "aired": aired_n,
            "minutes": sum(p["min"] or 0 for p in ps),
            "first": dates[0][:10] if dates else None, "last": dates[-1][:10] if dates else None,
            "avgEpisodeRating": round(sum(ep_ratings) / len(ep_ratings), 2) if ep_ratings else None,
            "myRating": mine.get(sid) or mine.get(norm(title)),
            "nextUp": next_up,
            "finished": sid in finished or norm(title) in finished_titles,
        })
    out_shows.sort(key=lambda s: -s["plays"])

    # ---- movies ----
    by_movie = collections.defaultdict(list)
    for p in out_plays:
        if p["type"] == "movie":
            by_movie[(p["title"], p["year"], p["id"])].append(p)
    out_movies = []
    for (title, year, mid), ps in by_movie.items():
        i = info(mid) if mid else {"rating": None, "votes": None, "genres": [], "runtime": None}
        dates = sorted(p["d"] for p in ps if p["d"])
        out_movies.append({
            "title": title, "year": year, "id": mid, "rating": i["rating"], "votes": i["votes"],
            "genres": i["genres"], "runtime": i["runtime"], "plays": len(ps),
            "last": dates[-1][:10] if dates else None,
            "myRating": mine.get(mid) or mine.get(norm(title)),
        })
    out_movies.sort(key=lambda m: m["last"] or "", reverse=True)

    # ---- your ratings (including titles rated but not in the history) ----
    out_my = []
    for r in my_ratings:
        i = info(r["imdb_id"]) if r["imdb_id"] else {"rating": None, "votes": None}
        out_my.append({"type": r["type"], "title": r["title"], "year": to_int(r["year"]), "id": r["imdb_id"] or None,
                       "mine": int(r["rating"]), "imdb": i["rating"]})
    # Stars given on the site (1-5), in the same three buckets as Trakt's ratings (3, 7, 10).
    rated_ids = {r["imdb_id"] for r in my_ratings if r["imdb_id"]}
    for t, e in quiz_seen.items():
        if not e["stars"] or t in rated_ids:
            continue
        stars = round(sum(e["stars"]) / len(e["stars"]), 1)
        r = e["row"]
        out_my.append({"type": r["type"], "title": r["title"], "year": to_int(r.get("year")), "id": t,
                       "mine": 10 if stars >= 4.5 else 7 if stars >= 2.5 else 3, "stars": stars,
                       "imdb": info(t)["rating"]})

    def seen_minutes(t, kind, i, seasons=None):
        """Estimated watch time for a title seen outside the history: a movie's runtime, or the aired
        episodes (episodes with an IMDb rating) of the seasons seen (all of them if None) times the
        series' episode runtime."""
        if kind != "show":
            return i.get("runtime"), None
        aired_eps = [e for s, eps in seen_show_eps.get(t, {}).items() if seasons is None or s in seasons
                     for e in eps if e in ratings]
        if not aired_eps or not i.get("runtime"):
            return None, len(aired_eps) or None
        return len(aired_eps) * i["runtime"], len(aired_eps)

    def seen_imdb(t, kind, i, seasons=None):
        """IMDb ratings of what was seen, for the page's average: (sum, count) over the aired
        episodes of the seasons seen, like the streamed plays; a movie (or a series with no
        episode data) counts once, with its own rating."""
        if kind == "show":
            eps = [ratings[e][0] for s, lst in seen_show_eps.get(t, {}).items() if seasons is None or s in seasons
                   for e in lst if e in ratings]
            if eps:
                return round(sum(eps), 1), len(eps)
        return (i["rating"], 1) if i.get("rating") is not None else (None, 0)

    # ---- titles watched outside the synced history (no dates) ----
    out_also = []
    for t, e in quiz_seen.items():
        if t in show_ids | movie_ids:
            continue
        r, i = e["row"], info(t)
        seasons = None if (r["type"] != "show" or e["all"]) else sorted(e["seasons"])
        mins, eps_n = seen_minutes(t, r["type"], i, seasons)
        imdb_sum, imdb_n = seen_imdb(t, r["type"], i, seasons)
        aired_seasons = sum(1 for eps in seen_show_eps.get(t, {}).values() if any(x in ratings for x in eps))
        out_also.append({"title": r["title"], "year": to_int(r.get("year")), "type": r["type"], "id": t,
                         "note": "Marked seen on the site", "answeredAt": e["at"] or None,
                         "rating": i["rating"], "votes": i["votes"], "genres": i["genres"],
                         "minutes": mins, "episodes": eps_n, "imdbSum": imdb_sum, "imdbN": imdb_n,
                         "seasons": seasons, "seasonsTotal": aired_seasons or None,
                         "stars": round(sum(e["stars"]) / len(e["stars"]), 1) if e["stars"] else None})
    for r in also_csv:
        t = resolve(r)
        if t:
            also_ids.add(t)
            also_csv_ids.add(t)
        if t and t in show_ids | movie_ids:
            continue  # it has since shown up in the synced history
        i = info(t) if t else {"rating": None, "votes": None, "genres": [], "runtime": None}
        mins, eps_n = seen_minutes(t, r["type"], i) if t else (None, None)
        imdb_sum, imdb_n = seen_imdb(t, r["type"], i) if t else (None, 0)
        out_also.append({"title": r["title"], "year": to_int(r.get("year")), "type": r["type"], "id": t,
                         "note": r.get("note") or "", "rating": i["rating"], "votes": i["votes"], "genres": i["genres"],
                         "minutes": mins, "episodes": eps_n, "imdbSum": imdb_sum, "imdbN": imdb_n})

    # ---- recommendations ----
    watched_ids = show_ids | movie_ids | also_ids
    watched_titles = {norm(r["title"]) for r in also_csv}
    out_recs, problems = [], []
    for r in recs_csv:
        t = resolve(r)
        if not t:
            problems.append(f"not found on IMDb: {r['title']} ({r.get('year')})")
        if (t and t in watched_ids) or norm(r["title"]) in watched_titles:
            problems.append(f"already watched, skipped: {r['title']}")
            continue
        i = info(t) if t else {"rating": None, "votes": None, "genres": [], "runtime": None, "startYear": None, "endYear": None}
        out_recs.append({
            "title": r["title"], "year": to_int(r.get("year")), "type": r["type"], "id": t,
            "because": r.get("because") or "", "why": r.get("why") or "",
            "rating": i["rating"], "votes": i["votes"], "genres": i["genres"], "runtime": i["runtime"],
            "endYear": i.get("endYear"), "top": (r.get("pick") or "").strip().lower() == "top",
        })
    for msg in problems:
        log("recommendations:", msg)
    for r in out_recs:
        r["curated"] = True

    # ---- recommendations by genre, from IMDb ----
    # "Because": the titles from the history (and seen before) that share the most genres with
    # the pick, favoring the same kind (series or movie), the most watched and the best rated.
    taste = []
    for sh in out_shows:
        if sh["id"] and sh["watched"] >= 3:
            taste.append((sh["title"], "show", set(sh["genres"]), min(5.0, math.log2(1 + sh["watched"])), sh["rating"] or 0))
    for m in out_movies:
        if m["id"]:
            taste.append((m["title"], "movie", set(m["genres"]), 1.0, m["rating"] or 0))
    for a in out_also:
        stars = a.get("stars") or 0
        taste.append((a["title"], a["type"], set(a.get("genres") or []), 1.0 + max(0.0, stars - 3), a.get("rating") or 0))
    seen_rec_ids = {r["id"] for r in out_recs if r["id"]}
    seen_rec_titles = {norm(r["title"]) for r in out_recs}

    def because(c):
        g = set(c["genres"])
        need = min(2, len(g))
        scored = []
        for title, kind, tg, weight, rating in taste:
            if norm(title) == norm(c["title"]):
                continue
            overlap = len(g & tg)
            if overlap >= need and overlap:
                scored.append((overlap * 3 + (1 if kind == c["type"] else 0) + weight / 2 + rating / 10, title))
        scored.sort(reverse=True)
        picks = []
        for _, title in scored:
            if title not in picks:
                picks.append(title)
            if len(picks) == 3:
                break
        return ", ".join(picks)

    def score(c):   # IMDb rating, pulled toward 6.9 when votes are few
        m = 25_000 if c["type"] == "movie" else 10_000
        return (c["votes"] * c["rating"] + m * 6.9) / (c["votes"] + m)

    candidates = [c for c in rec_pool if c["id"] not in watched_ids and c["id"] not in seen_rec_ids
                  and norm(c["title"]) not in seen_rec_titles and norm(c["title"]) not in watched_titles]
    for c in candidates:
        c["score"] = round(score(c), 3)
    auto, short = {}, []
    for genre in REC_GENRES:
        for kind in ("show", "movie"):
            chosen = []
            for floor in REC_VOTE_TIERS[kind]:
                pool_g = sorted((c for c in candidates if c["type"] == kind and genre in c["genres"] and c["votes"] >= floor),
                                key=lambda c: -c["score"])
                # "Not interested" titles come on top of the REC_PER_GENRE, so hiding them leaves enough.
                chosen, kept = [], 0
                for c in pool_g:
                    if kept >= REC_PER_GENRE:
                        break
                    chosen.append(c)
                    kept += c["id"] not in not_interested
                if kept >= REC_PER_GENRE:
                    break
            if kept < REC_PER_GENRE:
                short.append(f"{genre} {kind}s: {kept}")
            for c in chosen:
                auto[c["id"]] = c
    for c in sorted(auto.values(), key=lambda c: -c["score"]):
        out_recs.append({"title": c["title"], "year": c["year"], "type": c["type"], "id": c["id"],
                         "because": because(c), "why": "", "rating": c["rating"], "votes": c["votes"],
                         "genres": c["genres"], "runtime": c["runtime"], "endYear": c["endYear"],
                         "top": False, "curated": False, "score": c["score"]})
    log(f"Recommendations by genre: {len(auto)} from IMDb" + (f"; fewer than {REC_PER_GENRE} for " + ", ".join(short) if short else ""))

    # ---- pick up where you left off ----
    # Unfinished, well-rated shows that are still "live": watched in the past three years,
    # or at least halfway through. Shows sampled once years ago are left out.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1095)).strftime("%Y-%m-%d")
    cont = [s for s in out_shows if s["nextUp"] and s["aired"] and s["watched"] >= 2 and not s["finished"]
            and s["watched"] < s["aired"] and (s["rating"] or 0) >= 7.0
            and ((s["last"] or "") >= cutoff or s["watched"] / s["aired"] >= 0.5)]
    cont.sort(key=lambda s: (s["last"] or ""), reverse=True)

    per_title = [sum(e["stars"]) / len(e["stars"]) for e in quiz_seen.values() if e["stars"]]
    dashboard = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "plays": out_plays, "shows": out_shows, "movies": out_movies, "myRatings": out_my,
        "recommendations": out_recs, "recGenres": REC_GENRES, "notInterested": sorted(not_interested), "alsoWatched": out_also,
        "quizAnswered": len(quiz_latest),
        # Stars given on the site: one average per title (a series' seasons averaged first).
        "myStars": {"avg": round(sum(per_title) / len(per_title), 2) if per_title else None, "count": len(per_title),
                    "dist": [sum(1 for x in per_title if round(x) == n) for n in range(1, 6)]},
        # Every current answer (key: title ID, or ID:S<season>) and the titles in the synced
        # history, so the page's search can show what's already known about a title.
        "quizAnswers": {(t if s is None else f"{t}:S{s}"): [r["answer"], to_int(r.get("stars"))]
                        for (t, s), r in quiz_latest.items()},
        "historyIds": sorted(show_ids | movie_ids),
        "continueWatching": [{"title": s["title"], "id": s["id"], "watched": s["watched"], "aired": s["aired"],
                              "last": s["last"], "rating": s["rating"], "nextUp": s["nextUp"]} for s in cont],
    }
    with open(DATA / "dashboard.json", "w", encoding="utf-8") as f:
        json.dump(dashboard, f, ensure_ascii=False, separators=(",", ":"))
    with open(DATA / "episodes.json", "w", encoding="utf-8") as f:
        json.dump(episodes_out, f, ensure_ascii=False, separators=(",", ":"))

    # ---- "Have I seen it?" pool: most-voted titles not watched, rated or answered yet ----
    # Series are asked season by season: a series stays in the pool while it has aired seasons
    # that haven't been answered (a season that airs later is asked about then).
    rated_or_watched = show_ids | movie_ids | also_csv_ids | rated_ids
    known_titles = {(norm(r["title"]), to_int(r.get("year"))) for r in my_ratings + also_csv}

    seasons_by_show = collections.defaultdict(list)
    for (show, n), st in season_stats.items():
        if st[0]:
            seasons_by_show[show].append({"n": n, "year": ep_year.get(st[3]), "eps": st[0],
                                          "r": round(st[1] / st[0], 1)})
    for v in seasons_by_show.values():
        v.sort(key=lambda x: x["n"])

    def pick(rows, n, kind):
        rows = [r for r in rows if r["tconst"] not in rated_or_watched
                and (norm(r["primaryTitle"]), to_int(r["startYear"])) not in known_titles]
        if kind == "movie":
            rows = [r for r in rows if r["tconst"] not in quiz_answered]
        else:
            rows = [r for r in rows if None not in quiz_answered.get(r["tconst"], ())]
        rows.sort(key=lambda r: ratings[r["tconst"]][1], reverse=True)
        out = []
        for r in rows:
            if kind == "show":
                answered = quiz_answered.get(r["tconst"], ())
                if not [x for x in seasons_by_show.get(r["tconst"], []) if x["n"] not in answered]:
                    continue
            out.append(r)
            if len(out) >= n:
                break
        return out

    queues = {
        "movie": pick(pool["movie"], QUIZ_POOL_MOVIES, "movie"),
        "show": pick(pool["show"], QUIZ_POOL_SHOWS, "show"),
        "recent_movie": pick(pool["recent_movie"], QUIZ_POOL_RECENT_MOVIES, "movie"),
        "recent_show": pick(pool["recent_show"], QUIZ_POOL_RECENT_SHOWS, "show"),
    }
    quiz, used = [], set()
    cycle = ["recent_movie", "movie", "recent_show", "movie", "recent_movie", "show"]
    while any(queues.values()):
        for name in cycle:
            q = queues[name]
            while q and q[0]["tconst"] in used:
                q.pop(0)
            if not q:
                continue
            r = q.pop(0)
            used.add(r["tconst"])
            rating, votes = ratings[r["tconst"]]
            genres = nn(r["genres"])
            item = {"id": r["tconst"], "title": r["primaryTitle"],
                    "type": "movie" if r["titleType"] == "movie" else "show",
                    "year": to_int(r["startYear"]), "endYear": to_int(r["endYear"]),
                    "rating": rating, "votes": votes,
                    "genres": genres.split(",") if genres else [],
                    "runtime": to_int(r["runtimeMinutes"]), "recent": name.startswith("recent")}
            if item["type"] == "show":
                item["seasons"] = seasons_by_show.get(r["tconst"], [])
            quiz.append(item)
    with open(DATA / "quiz.json", "w", encoding="utf-8") as f:
        json.dump(quiz, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Quiz: {len(quiz)} titles in the pool ({sum(q['recent'] for q in quiz)} recent); {len(quiz_latest)} answers "
        f"({len(quiz_seen)} titles seen)")

    # ---- the page's search: titles, and the seasons of each series, split into small files ----
    out_dir = DATA / "search"
    (out_dir / "seasons").mkdir(parents=True, exist_ok=True)
    search.sort(key=lambda e: -e[5])
    with open(out_dir / "titles.json", "w", encoding="utf-8") as f:
        json.dump(search, f, ensure_ascii=False, separators=(",", ":"))
    shards = collections.defaultdict(dict)
    for e in search:
        if e[3] == "s" and e[0] in seasons_by_show:
            shards[e[0][-2:]][e[0]] = [[x["n"], x["year"], x["eps"], x["r"]] for x in seasons_by_show[e[0]]]
    for k in (f"{i:02d}" for i in range(100)):
        with open(out_dir / "seasons" / f"{k}.json", "w", encoding="utf-8") as f:
            json.dump(shards.get(k, {}), f, ensure_ascii=False, separators=(",", ":"))
    log(f"Search: {len(search)} titles, seasons for {sum(len(v) for v in shards.values())} series")

    rated = sum(1 for p in out_plays if p["r"] is not None)
    log(f"Plays with an IMDb rating: {rated}/{len(out_plays)}; shows: {len(out_shows)}; movies: {len(out_movies)}; "
        f"recommendations: {len(out_recs)}; episodes listed: {sum(len(v) for v in episodes_out.values())}")


if __name__ == "__main__":
    main()
