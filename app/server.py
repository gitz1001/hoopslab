"""Flask JSON API + static single-page site.  Run: python -m app  (http://127.0.0.1:8050)"""
import gzip
import json
from statistics import NormalDist
import logging
import math
import os
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from nbastats import db

from . import analysis
from .catalog import LEAGUE_STATS, PLAYER_STATS, TEAM_STATS, as_json

STATIC = Path(__file__).parent / "static"
app = Flask(__name__, static_folder=None)
app.json.sort_keys = False

API_CACHE_SECONDS = int(os.environ.get("NBA_API_CACHE_SECONDS", "600"))
# The form lab loads MediaPipe (JS + WebAssembly) from jsDelivr and its pose model from Google's
# model bucket, and plays the user's own video from a local blob: URL (never uploaded).
CSP = ("default-src 'self'; script-src 'self' https://cdn.jsdelivr.net 'wasm-unsafe-eval'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "worker-src 'self' blob:; "
       "connect-src 'self' https://cdn.jsdelivr.net https://storage.googleapis.com")


@app.after_request
def production_headers(resp):
    """Compression, caching and basic security headers (no extra dependencies)."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    if request.path.startswith("/api/") and resp.status_code == 200:
        resp.headers["Cache-Control"] = f"public, max-age={API_CACHE_SECONDS}"
    elif request.path.endswith((".js", ".css")):
        resp.headers["Cache-Control"] = "public, max-age=3600"
    if (resp.status_code == 200 and not resp.direct_passthrough
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and resp.mimetype in ("application/json", "text/html", "text/css", "application/javascript", "text/javascript")
            and "Content-Encoding" not in resp.headers):
        data = resp.get_data()
        if len(data) > 1024:
            resp.set_data(gzip.compress(data, compresslevel=5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
            resp.headers["Content-Length"] = str(len(resp.get_data()))
    return resp


@app.get("/healthz")
def healthz():
    """Liveness/readiness probe: the database opens and has data."""
    try:
        n = q("SELECT count(*) n FROM player_season_full")["n"].iloc[0]
        return jsonify({"status": "ok", "player_seasons": int(n)})
    except Exception as e:  # noqa: BLE001 - report any failure to the probe
        return jsonify({"status": "error", "error": str(e)}), 503


def q(sql, params=()):
    con = db.connect()
    try:
        return db.read_sql(con, sql, params)
    finally:
        con.close()


def clean(obj):
    """Make pandas/numpy output JSON safe (NaN -> null)."""
    if isinstance(obj, pd.DataFrame):
        obj = obj.replace({np.nan: None}).to_dict("records")
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        return None if math.isnan(obj) or math.isinf(obj) else float(obj)
    return obj


def ok(obj):
    return jsonify(clean(obj))


# ------------------------------------------------------------------ precomputed results
# `python -m nbastats export` stores the heavy analysis results (records, similar players,
# clusters, aging curves, ...) in a `precomputed` table, so a small server (Render free: 0.1 CPU,
# 512 MB) answers them with one indexed read. Without that table everything is computed live.

_HAS_PC = None


def precomputed(key):
    global _HAS_PC
    if _HAS_PC is None:
        _HAS_PC = _has("precomputed")
    if not _HAS_PC:
        return None
    con = db.connect()
    try:
        row = con.execute("SELECT json FROM precomputed WHERE key = ?", (key,)).fetchone()
    finally:
        con.close()
    return None if row is None else json.loads(row[0])


def cached(key, fn, missing=None):
    """Precomputed value for key, else compute it. With `missing` set, a precomputed table
    that lacks the key means "precompute covered everything and this one has no result"."""
    v = precomputed(key)
    if v is not None:
        return v
    if missing is not None and _HAS_PC:
        return missing
    return clean(fn())


def arg_season():
    s = request.args.get("season")
    if s:
        return s
    return q("SELECT max(season) s FROM player_season_full")["s"].iloc[0]


def safe_col(col, allowed):
    if col not in allowed:
        raise ValueError(f"unknown stat {col}")
    return col


PLAYER_COLS = list(PLAYER_STATS)
ID_COLS = ["player_id", "player_name", "season", "team_id", "team_abbreviation", "age", "pos"]
EXTRA_COLS = ["college", "country", "draft_year"]


def player_cols():
    """Catalog columns that exist in the table (an older database may lack newer sources)."""
    con = db.connect()
    have = {r[1] for r in con.execute("PRAGMA table_info(player_season_full)")}
    con.close()
    return [c for c in ID_COLS + EXTRA_COLS + PLAYER_COLS if c in have]


# ------------------------------------------------------------------ meta

@app.get("/api/meta")
def meta():
    seasons = q("SELECT DISTINCT season FROM player_season_full ORDER BY season DESC")["season"]
    hist = []
    con = db.connect()
    if db.table_exists(con, "bref_history"):
        hist = db.read_sql(con, "SELECT DISTINCT season FROM bref_history ORDER BY season DESC")["season"].tolist()
    con.close()
    return ok({"seasons": seasons.tolist(), "history_seasons": hist,
               "player_stats": as_json(PLAYER_STATS), "team_stats": as_json(TEAM_STATS),
               "league_stats": {k: {"label": v[0], "fmt": v[1]} for k, v in LEAGUE_STATS.items()}})


@app.get("/api/search")
def search():
    term = f"%{request.args.get('q', '').strip()}%"
    df = q("""SELECT p.player_id, p.name, p.from_year, p.to_year,
                     (SELECT count(*) FROM player_season_full f WHERE f.player_id=p.player_id) n
              FROM players p WHERE p.name LIKE ? ORDER BY n DESC, p.to_year DESC LIMIT 12""",
           (term,))
    teams = q("SELECT team_id, abbr, name FROM teams WHERE name LIKE ? OR abbr LIKE ? LIMIT 5",
              (term, term))
    return ok({"players": df, "teams": teams})


# ------------------------------------------------------------------ dashboard

@app.get("/api/dashboard")
def dashboard():
    season = arg_season()
    lg = q("SELECT * FROM league_season WHERE season=?", (season,))
    prev = q("SELECT * FROM league_season WHERE season < ? ORDER BY season DESC LIMIT 1", (season,))
    leaders = {}
    for stat, min_gp in [("pts_pg", 58), ("reb_pg", 58), ("ast_pg", 58), ("per", 0),
                         ("bpm", 0), ("ws", 0), ("ts_pct", 0), ("net_diff", 0)]:
        where = "gp >= ?" if min_gp else "min >= ?"
        val = min_gp if min_gp else 1500
        leaders[stat] = q(f"""SELECT player_id, player_name, team_abbreviation, {stat} v
                               FROM player_season_full WHERE season=? AND {where}
                               AND {stat} IS NOT NULL ORDER BY {stat} DESC LIMIT 5""",
                          (season, val))
    teams = q("""SELECT team_id, team_abbr, team_name, w, l, off_rating, def_rating, net_rating,
                        pace, conference FROM team_season_full WHERE season=?""", (season,))
    return ok({"season": season, "league": lg, "prev": prev, "leaders": leaders, "teams": teams})


# ------------------------------------------------------------------ players

@app.get("/api/players")
def players():
    season = arg_season()
    min_gp = int(request.args.get("min_gp", 0))
    min_min = int(request.args.get("min_min", 0))
    df = q(f"""SELECT {', '.join(player_cols())} FROM player_season_full
               WHERE season=? AND gp >= ? AND min >= ?""", (season, min_gp, min_min))
    return ok({"season": season, "rows": df})


@app.get("/api/player/<int:pid>")
def player(pid):
    bio = q("SELECT * FROM players WHERE player_id=?", (pid,))
    seasons = q("SELECT * FROM player_season_full WHERE player_id=? ORDER BY season", (pid,))
    po = q("""SELECT season, team_abbreviation, gp, min, pts, reb, ast, stl, blk, fgm, fga,
                     fg3m, fg3a, ftm, fta, plus_minus
              FROM player_season_playoffs WHERE player_id=? ORDER BY season""", (pid,))
    if seasons.empty and bio.empty:
        return ok({"error": "not found"}), 404
    season = request.args.get("season") or (seasons.season.iloc[-1] if len(seasons) else None)
    games = q("""SELECT game_id, game_date, matchup, wl, season_type, min, pts, reb, ast, stl,
                        blk, tov, fgm, fga, fg3m, fg3a, ftm, fta, plus_minus, game_score
                 FROM player_game WHERE player_id=? AND season=? ORDER BY game_date""",
              (pid, season))
    career = None
    if len(seasons):
        tot = seasons[["gp", "min", "pts", "reb", "ast", "stl", "blk", "tov", "fgm", "fga",
                       "fg3m", "fg3a", "ftm", "fta"]].sum()
        career = {k: float(v) for k, v in tot.items()}
        for k in ["pts", "reb", "ast", "stl", "blk"]:
            career[f"{k}_pg"] = career[k] / career["gp"] if career["gp"] else None
        career["ts_pct"] = career["pts"] / (2 * (career["fga"] + 0.44 * career["fta"]))
        for k in ["ws", "vorp"]:
            career[k] = float(seasons[k].sum()) if k in seasons else None
    bref_hist = pd.DataFrame()
    con = db.connect()
    if db.table_exists(con, "bref_history"):
        cols = """season, teams, age, pos, games g, mp, pts, trb, ast, stl, blk, fg, fga,
                  fg3, fg3a, ft, fta, per, ws, bpm, vorp"""
        if "bref_id" in seasons and seasons["bref_id"].notna().any():
            bref_hist = db.read_sql(con, f"SELECT {cols} FROM bref_history WHERE bref_id=? ORDER BY season",
                                    (seasons["bref_id"].dropna().iloc[0],))
        elif len(bio):
            # retired before 1996-97: match Basketball Reference history by name
            bref_hist = db.read_sql(con, f"SELECT {cols} FROM bref_history WHERE bref_name=? ORDER BY season",
                                    (bio["name"].iloc[0],))
    con.close()
    return ok({"bio": bio, "seasons": seasons, "playoffs": po, "season": season,
               "games": games, "career": career, "radar": analysis.RADAR, "history": bref_hist})


@app.get("/api/player/<int:pid>/extras")
def player_extras(pid):
    """Percentiles and similar players, loaded after the main player page has rendered."""
    season = request.args.get("season")
    if not season:
        return ok({"percentiles": None, "similar": []})
    sim = cached(f"similar:{pid}:{season}", lambda: analysis.similar(pid, season), missing=[])
    return ok({"percentiles": analysis.percentiles(pid, season), "similar": sim})


# ------------------------------------------------------------------ teams

@app.get("/api/teams")
def teams():
    season = arg_season()
    df = q("SELECT * FROM team_season_full WHERE season=? ORDER BY w_pct DESC", (season,))
    return ok({"season": season, "rows": df})


@app.get("/api/team/<int:tid>")
def team(tid):
    season = arg_season()
    info = q("SELECT * FROM teams WHERE team_id=?", (tid,))
    row = q("SELECT * FROM team_season_full WHERE team_id=? AND season=?", (tid, season))
    history = q("""SELECT season, w, l, w_pct, off_rating, def_rating, net_rating, pace,
                          playoffrank, conference FROM team_season_full WHERE team_id=?
                   ORDER BY season""", (tid,))
    roster = q(f"""SELECT {', '.join(player_cols())} FROM player_season_full
                   WHERE season=? AND team_id=? ORDER BY min DESC""", (season, tid))
    onoff = q("""SELECT o.*, p.name player_name FROM player_onoff o
                 LEFT JOIN players p ON p.player_id=o.player_id
                 WHERE o.season=? AND o.team_id=? ORDER BY o.on_min DESC""", (season, tid))
    games = q("""SELECT game_id, game_date, matchup, wl, season_type, pts, plus_minus, fgm, fga,
                        fg3m, fg3a, reb, ast, tov FROM team_game WHERE team_id=? AND season=?
                 ORDER BY game_date""", (tid, season))
    franchise = q("SELECT * FROM franchise_history WHERE team_id=?", (tid,))
    return ok({"season": season, "info": info, "row": row, "history": history,
               "roster": roster, "onoff": onoff, "games": games, "franchise": franchise})


@app.get("/api/standings")
def standings():
    season = arg_season()
    df = q("""SELECT team_id, team_abbr, team_name, conference, division, playoffrank, w, l,
                     w_pct, conferencegamesback, home, road, l10, strcurrentstreak,
                     pts_pg, opp_pts_pg, net_rating, pyth_w, luck, clinchindicator
              FROM team_season_full WHERE season=? ORDER BY conference, playoffrank""",
           (season,))
    return ok({"season": season, "rows": df})


# ------------------------------------------------------------------ leaders & records

@app.get("/api/leaders")
def leaders():
    season = request.args.get("season", "all")
    stat = safe_col(request.args.get("stat", "pts_pg"), PLAYER_STATS)
    min_gp = int(request.args.get("min_gp", 0))
    min_min = int(request.args.get("min_min", 0))
    limit = min(int(request.args.get("limit", 25)), 200)
    better = PLAYER_STATS[stat][3]
    order = "ASC" if better is False else "DESC"
    where, params = ["gp >= ?", "min >= ?", f"{stat} IS NOT NULL"], [min_gp, min_min]
    if season != "all":
        where.append("season = ?")
        params.append(season)
    df = q(f"""SELECT player_id, player_name, season, team_abbreviation, gp, min, {stat} v
               FROM player_season_full WHERE {' AND '.join(where)}
               ORDER BY {stat} {order} LIMIT ?""", (*params, limit))
    return ok({"stat": stat, "rows": df})


GAME_RECORD_STATS = {"pts": "Points", "reb": "Rebounds", "ast": "Assists", "stl": "Steals",
                     "blk": "Blocks", "fg3m": "3-pointers", "ftm": "Free throws",
                     "game_score": "Game Score", "plus_minus": "Plus/minus"}


@app.get("/api/records")
def records():
    season = request.args.get("season", "all")
    stype = request.args.get("season_type", "Regular Season")
    return ok(cached(f"records:{season}:{stype}", lambda: _records(season, stype)))


@lru_cache(maxsize=64)
def _records(season, season_type):
    filt, params = "season_type = ?", [season_type]
    if season != "all":
        filt += " AND season = ?"
        params.append(season)
    single = {}
    # the served database carries a precomputed top-25-per-season table instead of big indexes
    src = "player_game_top" if _has("player_game_top") else "player_game"
    for stat, label in GAME_RECORD_STATS.items():
        single[stat] = q(f"""SELECT player_id, player_name, team_abbreviation, game_date,
                                    matchup, wl, {stat} v, pts, reb, ast
                             FROM {src} WHERE {filt} AND {stat} IS NOT NULL
                             ORDER BY {stat} DESC LIMIT 10""", params)
    triple = q(f"""SELECT player_id, player_name, count(*) n FROM player_game WHERE {filt}
                   AND triple_double = 1
                   GROUP BY player_id ORDER BY n DESC LIMIT 15""", params)
    team_games = {
        "Most points": q(f"""SELECT team_abbreviation, game_date, matchup, wl, pts v
                             FROM team_game WHERE {filt} ORDER BY pts DESC LIMIT 10""", params),
        "Biggest wins": q(f"""SELECT team_abbreviation, game_date, matchup, wl, plus_minus v
                              FROM team_game WHERE {filt} ORDER BY plus_minus DESC LIMIT 10""",
                          params),
        "Most 3-pointers": q(f"""SELECT team_abbreviation, game_date, matchup, wl, fg3m v
                                 FROM team_game WHERE {filt} ORDER BY fg3m DESC LIMIT 10""",
                             params),
    }
    best_teams = q("""SELECT season, team_abbr, w, l, net_rating, off_rating, def_rating
                      FROM team_season_full ORDER BY net_rating DESC LIMIT 10""")
    alltime = q("SELECT * FROM alltime_leaders ORDER BY stat, rank")
    return clean({"single_game": single, "labels": GAME_RECORD_STATS, "triple_doubles": triple,
                  "team_games": team_games, "best_teams": best_teams, "alltime": alltime})


@app.get("/api/league")
def league():
    df = q("SELECT * FROM league_season ORDER BY season")
    con = db.connect()
    hist = pd.DataFrame()
    if db.table_exists(con, "bref_history"):
        # league-wide shooting trends before NBA.com coverage, from Basketball Reference totals
        hist = db.read_sql(con, """SELECT season, sum(pts) pts, sum(fga) fga, sum(fta) fta,
                                          sum(fg3a) fg3a, sum(fg3) fg3m, sum(fg) fgm
                                   FROM bref_history GROUP BY season ORDER BY season""")
        if not hist.empty:
            hist["ts_pct"] = hist.pts / (2 * (hist.fga + 0.44 * hist.fta))
            hist["efg_pct"] = (hist.fgm + 0.5 * hist.fg3m) / hist.fga
            hist["fg3a_rate"] = hist.fg3a / hist.fga
            hist["fg3_pct"] = hist.fg3m / hist.fg3a
            hist["fta_rate"] = hist.fta / hist.fga
    zones = pd.DataFrame()
    have = {r[1] for r in con.execute("PRAGMA table_info(player_season_full)")}
    if "ra_fga" in have:
        zones = db.read_sql(con, """SELECT season, sum(ra_fga) ra, sum(paint_fga) paint,
                                    sum(mid_fga) mid, sum(c3_fga) c3, sum(atb3_fga) atb3,
                                    sum(ra_fgm) ra_m, sum(paint_fgm) paint_m, sum(mid_fgm) mid_m,
                                    sum(c3_fgm) c3_m, sum(atb3_fgm) atb3_m
                                    FROM player_season_full GROUP BY season ORDER BY season""")
        zones = zones[zones.ra.notna() & (zones.ra > 0)]
    con.close()
    return ok({"rows": df, "history": hist, "zones": zones})


# ------------------------------------------------------------------ analysis

@app.get("/api/analysis/clusters")
def a_clusters():
    season, k = arg_season(), int(request.args.get("k", 8))
    return ok(cached(f"clusters:{season}:{k}", lambda: analysis.clusters(season, k)))


@app.get("/api/analysis/projections")
def a_projections():
    season = arg_season()
    return ok({"base_season": season,
               "rows": cached(f"projections:{season}", lambda: analysis.projections(season))})


@app.get("/api/analysis/compare")
def a_compare():
    pairs = []
    for item in request.args.get("ids", "").split(","):
        if ":" in item:
            pid, season = item.split(":")
            pairs.append((int(pid), season))
    return ok(analysis.compare(pairs))


@app.get("/api/analysis/shooters")
def a_shooters():
    """Shooter twin: most similar NBA shooter-seasons to a player-season (?id=&season=) or to
    a typed-in profile (?ft_pct=.82&fg3_pct=.36&..., all rates as fractions 0-1)."""
    n = min(max(int(request.args.get("n", 10)), 1), 25)
    league = cached("shooter_league", analysis.shooter_league)
    pid = request.args.get("id")
    if pid:
        season = arg_season()
        res = cached(f"shooters:{int(pid)}:{season}:{n}",
                     lambda: analysis.shooter_similar(int(pid), season, n))
        return ok({"mode": "player", "features": analysis.SHOOTING, "league": league, **res})
    profile = {}
    for c in analysis.SHOOTING_INPUT:
        v = request.args.get(c)
        if v not in (None, ""):
            x = float(v)
            if not 0 <= x <= 1:
                raise ValueError(f"{c} must be a fraction between 0 and 1")
            profile[c] = x
    return ok({"mode": "custom", "features": analysis.SHOOTING, "inputs": analysis.SHOOTING_INPUT,
               "league": league, **analysis.shooter_match(profile, n)})


@app.get("/api/analysis/aging")
def a_aging():
    stat = safe_col(request.args.get("stat", "bpm"), PLAYER_STATS)
    return ok({"stat": stat, "rows": cached(f"aging:{stat}", lambda: analysis.aging_curve(stat))})


@app.get("/api/analysis/scatter")
def a_scatter():
    kind = request.args.get("kind", "players")
    season = arg_season()
    catalog = PLAYER_STATS if kind == "players" else TEAM_STATS
    x = safe_col(request.args.get("x"), catalog)
    y = safe_col(request.args.get("y"), catalog)
    if kind == "players":
        min_min = int(request.args.get("min_min", 1000))
        df = q(f"""SELECT player_id id, player_name name, team_abbreviation team, {x} x, {y} y
                   FROM player_season_full WHERE season=? AND min>=? AND {x} IS NOT NULL
                   AND {y} IS NOT NULL""", (season, min_min))
    else:
        df = q(f"""SELECT team_id id, team_abbr name, team_abbr team, {x} x, {y} y
                   FROM team_season_full WHERE season=?""", (season,))
    r = float(df.x.corr(df.y)) if len(df) > 2 else None
    return ok({"rows": df, "r": r})


@app.get("/api/analysis/winmodel")
def a_winmodel():
    return ok(cached("winmodel", analysis.win_model))


@app.get("/api/analysis/team_trend")
def a_team_trend():
    stat = safe_col(request.args.get("stat", "net_rating"), TEAM_STATS)
    df = q(f"SELECT season, team_abbr, {stat} v FROM team_season_full ORDER BY season")
    return ok({"stat": stat, "rows": df})


@app.get("/api/analysis/draft")
def a_draft():
    return ok(cached("draft", _draft))


def _draft():
    """Career value by draft slot, for drafts whose careers fall inside the stored seasons."""
    con = db.connect()
    if not db.table_exists(con, "draft_history"):
        con.close()
        return {"picks": [], "classes": [], "steals": [], "draft": []}
    last = int(db.read_sql(con, "SELECT max(season) s FROM player_season_full")["s"].iloc[0][:4])
    first = int(db.read_sql(con, "SELECT min(season) s FROM player_season_full")["s"].iloc[0][:4])
    df = db.read_sql(con, """
        SELECT d.person_id player_id, d.player_name, CAST(d.season AS INTEGER) draft_year,
               d.overall_pick, d.team_abbreviation, d.organization,
               count(f.season) seasons, coalesce(sum(f.min), 0) minutes,
               coalesce(sum(f.ws), 0) ws, coalesce(sum(f.vorp), 0) vorp, max(f.bpm) best_bpm
        FROM draft_history d LEFT JOIN player_season_full f ON f.player_id = d.person_id
        WHERE CAST(d.season AS INTEGER) BETWEEN ? AND ? AND d.overall_pick > 0
        GROUP BY d.person_id, d.season""", (first, last))
    con.close()
    mature_through = last - 6  # give careers at least six seasons to play out
    mature = df[df.draft_year <= mature_through]
    picks = mature.groupby("overall_pick").agg(
        n=("player_id", "size"), avg_ws=("ws", "mean"), median_ws=("ws", "median"),
        avg_seasons=("seasons", "mean"),
        hit_rate=("seasons", lambda s: float((s >= 5).mean()))).reset_index()
    best = (mature.sort_values("ws", ascending=False).groupby("overall_pick").head(1)
            [["overall_pick", "player_id", "player_name", "draft_year", "ws"]])
    picks = picks.merge(best.rename(columns={"player_id": "best_id", "player_name": "best_name",
                                             "draft_year": "best_year", "ws": "best_ws"}),
                        on="overall_pick", how="left")
    picks = picks[picks.overall_pick <= 60]
    classes = (df.groupby("draft_year").agg(total_ws=("ws", "sum"), players=("player_id", "size"))
               .reset_index())
    steals = (df[df.overall_pick >= 15].sort_values("ws", ascending=False).head(15)
              [["player_id", "player_name", "draft_year", "overall_pick", "team_abbreviation", "ws"]])
    return {"picks": picks, "classes": classes, "steals": steals, "draft": df,
            "mature_through": mature_through}


@app.get("/api/analysis/origins")
def a_origins():
    season = arg_season()
    con = db.connect()
    have = {r[1] for r in con.execute("PRAGMA table_info(player_season_full)")}
    if "country" not in have:
        con.close()
        return ok({"trend": [], "countries": [], "colleges": []})
    trend = db.read_sql(con, """
        SELECT season,
               sum(CASE WHEN country IS NOT NULL AND country <> 'USA' THEN min ELSE 0 END) * 1.0
                 / sum(min) intl_min_share,
               count(DISTINCT CASE WHEN country <> 'USA' THEN player_id END) intl_players,
               count(DISTINCT country) countries,
               sum(height_in * min) / sum(CASE WHEN height_in IS NOT NULL THEN min END) avg_height,
               sum(age * min) / sum(min) avg_age
        FROM player_season_full GROUP BY season ORDER BY season""")
    countries = db.read_sql(con, """SELECT country, count(*) players, sum(min) minutes,
                                    group_concat(player_name, ', ') names
                                    FROM (SELECT * FROM player_season_full WHERE season=?
                                          ORDER BY min DESC)
                                    WHERE country IS NOT NULL GROUP BY country
                                    ORDER BY minutes DESC LIMIT 25""", (season,))
    colleges = db.read_sql(con, """SELECT college, count(*) players, sum(min) minutes,
                                   group_concat(player_name, ', ') names
                                   FROM (SELECT * FROM player_season_full WHERE season=?
                                         ORDER BY min DESC)
                                   WHERE college IS NOT NULL AND college NOT IN ('None', '')
                                   GROUP BY college ORDER BY minutes DESC LIMIT 25""", (season,))
    con.close()
    for d in (countries, colleges):
        d["names"] = d["names"].map(lambda s: ", ".join(str(s).split(", ")[:4]))
    return ok({"trend": trend, "countries": countries, "colleges": colleges})


# ------------------------------------------------------------------ advanced models

@app.get("/api/analysis/impact")
def a_impact():
    season = arg_season()
    min_min = int(request.args.get("min_min", 500))
    cols = [c for c in ["player_id", "player_name", "team_id", "team_abbreviation", "age", "pos",
                        "gp", "min", "poss", "impact", "o_impact", "d_impact", "war",
                        "box_impact", "o_box", "d_box", "rapm", "rapm_o", "rapm_d", "rapm_poss",
                        "bpm", "net_diff"] if c in player_cols() + ["poss", "rapm_poss"]]
    df = q(f"SELECT {', '.join(cols)} FROM player_season_full WHERE season=? AND min>=?",
           (season, min_min))
    coefs = q("SELECT * FROM box_model_coefs") if _has("box_model_coefs") else pd.DataFrame()
    has_rapm = bool(df["rapm"].notna().any()) if "rapm" in df else False
    corr = cached("impact_corr", _impact_corr)
    return ok({"season": season, "rows": df, "coefs": coefs, "has_rapm": has_rapm, "corr": corr})


def _impact_corr():
    corr = {}
    for k in ("bpm", "per", "ws_per_48", "net_diff", "pie"):
        t = q(f"SELECT impact, {k} v FROM player_season_full WHERE min >= 1000")
        corr[k] = float(t["impact"].corr(t["v"])) if len(t) > 10 else None
    return corr


def _has(table):
    con = db.connect()
    try:
        return db.table_exists(con, table)
    finally:
        con.close()


@app.get("/api/analysis/power")
def a_power():
    season = arg_season()
    teams = q("""SELECT team_id, team_abbr, team_name, conference, w, l, net_rating, srs, mov, sos,
                        elo_end, elo_peak, pyth_w FROM team_season_full WHERE season=?""", (season,))
    games = q("""SELECT game_date, home_id, home, away_id, away, home_pts, away_pts,
                        home_elo_post, away_elo_post, home_win_prob, season_type
                 FROM game_elo WHERE season=? ORDER BY game_date""", (season,))
    best = q("""SELECT season, team_abbr, w, l, elo_peak, elo_end, srs FROM team_season_full
                WHERE elo_peak IS NOT NULL ORDER BY elo_peak DESC LIMIT 12""")
    cal = q("""SELECT home_win_prob p, home_pts > away_pts won FROM game_elo
               WHERE season_type='Regular Season'""")
    cal["bucket"] = (cal["p"] * 10).clip(0, 9.999).astype(int)
    calib = cal.groupby("bucket").agg(pred=("p", "mean"), actual=("won", "mean"), n=("won", "size")).reset_index()
    stats = {"accuracy": float(((cal.p > 0.5) == cal.won.astype(bool)).mean()),
             "brier": float(((cal.p - cal.won) ** 2).mean()), "games": int(len(cal))}
    return ok({"season": season, "teams": teams, "games": games, "best": best,
               "calibration": calib, "stats": stats})


def _series_prob(p_home, p_road):
    """Best-of-7 with 2-2-1-1-1 home court: exact probability the higher seed wins."""
    home_games = [1, 1, 0, 0, 1, 0, 1]
    probs = {(0, 0): 1.0}
    win = 0.0
    for g in range(7):
        nxt = {}
        for (w, l), pr in probs.items():
            p = p_home if home_games[g] else p_road
            for dw, dl, pp in ((1, 0, p), (0, 1, 1 - p)):
                k = (w + dw, l + dl)
                if k[0] == 4:
                    win += pr * pp
                elif k[1] < 4:
                    nxt[k] = nxt.get(k, 0) + pr * pp
        probs = nxt
    return win


@app.get("/api/analysis/predict")
def a_predict():
    from nbastats import matchup
    season = arg_season()
    home, away = int(request.args["home"]), int(request.args["away"])
    t = q("""SELECT team_id, team_abbr, team_name, elo_end, srs, net_rating, off_rating, def_rating,
                    pace, w, l FROM team_season_full WHERE season=? AND team_id IN (?, ?)""",
          (season, home, away))
    if len(t) < 2 or t[["elo_end", "srs", "off_rating", "def_rating", "pace"]].isna().any().any():
        return ok({"error": "both teams need a stored season with ratings"})
    t = t.set_index("team_id")
    hca = q("SELECT avg(hca) h FROM team_srs WHERE season=?", (season,))["h"].iloc[0] or 2.5
    lg = q("SELECT avg(off_rating) o FROM team_season_full WHERE season=?", (season,))["o"].iloc[0]
    out = {int(x) for x in request.args.get("out", "").split(",") if x.strip().isdigit()}
    roster = q("""SELECT player_id, player_name, team_id, gp, min_pg, impact, o_impact, d_impact
                  FROM player_season_full WHERE season=? AND team_id IN (?, ?) AND gp > 0
                  ORDER BY min DESC""", (season, home, away))
    r_rows = roster.to_dict("records")
    team_gp = {int(i): (t.loc[i, "w"] or 0) + (t.loc[i, "l"] or 0) for i in t.index}
    for p in r_rows:
        p["team_gp"] = team_gp.get(int(p["team_id"])) or None
    rest = None
    if "home_rest" in request.args and "away_rest" in request.args:
        rest = (int(request.args["home_rest"]), int(request.args["away_rest"]))
    fx = matchup.rest_effects(cached("rest_effects", _rest_rows)) if _has("team_rest") else {}
    sd = _game_sd(season)
    H, A = t.loc[home].to_dict(), t.loc[away].to_dict()
    pred = matchup.predict_game(
        H, A, hca, lg, rest, fx,
        [p for p in r_rows if p["team_id"] == home and p["player_id"] in out],
        [p for p in r_rows if p["team_id"] == away and p["player_id"] in out], sd=sd)
    p_road = NormalDist(0, sd).cdf(pred["spread"] - 2 * pred["factors"][1]["points"])
    pred["series"] = _series_prob(pred["p_home"], p_road)
    return ok({"home": H, "away": A, "hca": hca, "rest_effects": fx, "out": sorted(out),
               "roster": r_rows, "blend": pred})


def _rest_rows():
    """Average margin by days of rest (3 = 3+), split by home and road (see matchup.rest_effects)."""
    return q("""SELECT CASE WHEN rest >= 3 THEN 3 ELSE rest END r, home, count(*) n,
                       avg(plus_minus) margin
                FROM team_rest WHERE rest IS NOT NULL GROUP BY r, home""").to_dict("records")


@lru_cache(maxsize=64)
def _game_sd(season):
    """SD of regular-season margins around an SRS + home-court line, over this season and the two
    before it. That line uses end-of-season ratings, so this is a floor on the real forecast
    error; it is held at 12.5 or more. Falls back to 12.5 without stored games."""
    from nbastats import matchup
    if not (_has("game_elo") and _has("team_srs")):
        return matchup.GAME_SD
    y = int(season[:4])
    seasons = [f"{s}-{str(s + 1)[2:]}" for s in range(y - 2, y + 1)]
    marks = ",".join("?" * len(seasons))
    d = q(f"""SELECT g.home_pts - g.away_pts - (h.srs - a.srs + x.hca) res
              FROM game_elo g
              JOIN team_srs h ON h.season = g.season AND h.team_id = g.home_id
              JOIN team_srs a ON a.season = g.season AND a.team_id = g.away_id
              JOIN (SELECT season, avg(hca) hca FROM team_srs GROUP BY season) x ON x.season = g.season
              WHERE g.season_type = 'Regular Season' AND g.season IN ({marks})""", seasons)
    if len(d) < 500:
        return matchup.GAME_SD
    return max(matchup.GAME_SD, float(d.res.std()))


@app.get("/api/analysis/situational")
def a_situational():
    return ok(cached("situational", _situational))


def _situational():
    home = q("""SELECT season, avg(home_pts > away_pts) home_wpct, avg(home_pts - away_pts) home_margin
                FROM game_elo WHERE season_type='Regular Season' GROUP BY season ORDER BY season""")
    rest = q("""SELECT CASE WHEN rest >= 3 THEN 3 ELSE rest END r, count(*) n,
                       avg(wl='W') wpct, avg(plus_minus) margin
                FROM team_rest WHERE rest IS NOT NULL GROUP BY r ORDER BY r""")
    matchup = q("""SELECT CASE WHEN rest >= 2 THEN 2 ELSE rest END r,
                          CASE WHEN opp_rest >= 2 THEN 2 ELSE opp_rest END o, count(*) n,
                          avg(wl='W') wpct, avg(plus_minus) margin
                   FROM team_rest WHERE rest IS NOT NULL AND opp_rest IS NOT NULL
                   GROUP BY r, o""")
    b2b = q("""SELECT season, avg(rest = 0) b2b_share FROM team_rest WHERE rest IS NOT NULL
               GROUP BY season ORDER BY season""")
    return {"home": home, "rest": rest, "matchup": matchup, "b2b": b2b}


STICKY = ["pts_p100", "ast_pct", "reb_pct", "oreb_pct", "dreb_pct", "stl_p100", "blk_p100",
          "tov_p100", "usg_pct", "ts_pct", "efg_pct", "fg3_pct", "ft_pct", "fg2_pct", "fg3a_rate",
          "fta_rate", "mid_fg_pct", "ra_fg_pct", "c3_fg_pct", "per", "bpm", "ws_per_48",
          "net_diff", "on_net_rating", "impact", "box_impact", "rapm", "shot_making",
          "clutch_ts_pct", "clutch_pts_p36", "off_rating", "def_rating", "deflections_p36"]


@lru_cache(maxsize=4)
def _stickiness(min_min):
    have = set(player_cols()) | {"poss"}
    cols = [c for c in STICKY if c in have]
    df = q(f"SELECT player_id, season, min, {', '.join(cols)} FROM player_season_full WHERE min >= ?",
           (min_min,))
    df["start"] = df.season.str[:4].astype(int)
    nxt = df.copy()
    nxt["start"] -= 1
    pairs = df.merge(nxt, on=["player_id", "start"], suffixes=("", "_next"))
    out = []
    for c in cols:
        p = pairs[[c, f"{c}_next"]].dropna()
        if len(p) > 50:
            out.append({"stat": c, "r": float(p[c].corr(p[f"{c}_next"])), "n": int(len(p))})
    return sorted(out, key=lambda r: -r["r"])


@app.get("/api/analysis/stickiness")
def a_stickiness():
    m = int(request.args.get("min_min", 1000))
    return ok({"rows": cached(f"stickiness:{m}", lambda: _stickiness(m))})


@app.get("/api/analysis/lineups")
def a_lineups():
    season = arg_season()
    tid = request.args.get("team")
    min_min = int(request.args.get("min_min", 100))
    if not _has("lineups"):
        return ok({"rows": []})
    where, params = "season=? AND min>=?", [season, min_min]
    if tid:
        where += " AND team_id=?"
        params.append(int(tid))
    df = q(f"""SELECT group_name, team_id, team_abbreviation, gp, min, poss, off_rating, def_rating,
                     net_rating, pace, efg_pct, ts_pct FROM lineups WHERE {where}
              ORDER BY net_rating DESC""", params)
    return ok({"rows": df})


LINEUP_COLS = ["player_id", "player_name", "team_id", "min", "min_pg", "o_impact", "d_impact",
               "impact", "fg3_pct", "fg3a_p100", "blk_p100", "height_in", "ast_pct", "usg_pct",
               "dreb_pct"]


@app.get("/api/analysis/lineup_builder")
def a_lineup_builder():
    from nbastats import matchup
    season = arg_season()
    tid = int(request.args["team"])
    objective = request.args.get("objective", "net")
    have = set(player_cols())
    cols = [c for c in LINEUP_COLS if c in have]
    pool = q(f"""SELECT {', '.join(cols)} FROM player_season_full
                 WHERE season=? AND team_id=? AND min >= 200 ORDER BY min DESC LIMIT 13""",
             (season, tid)).to_dict("records")
    picked = [int(x) for x in request.args.get("players", "").split(",") if x.strip().isdigit()][:5]
    chosen = [p for p in pool if p["player_id"] in picked]
    rating = matchup.rate_lineup(chosen) if len(chosen) == 5 else None
    best = matchup.best_lineups(pool, objective, top=5) if len(pool) >= 5 else []
    bt = cached("lineup_backtest", _lineup_backtest)
    for r in best + ([rating] if rating else []):
        r["calibrated"] = matchup.calibrate(r["net"], bt)
    actual = {}
    if _has("lineups") and best + ([{"players": picked}] if rating else []):
        lu = q("""SELECT group_id, min, net_rating FROM lineups WHERE season=? AND team_id=?""",
               (season, tid))
        for r in lu.itertuples(index=False):
            actual[frozenset(matchup.lineup_ids(r.group_id))] = {"min": r.min, "net_rating": r.net_rating}
    for b in best:
        b["actual"] = actual.get(frozenset(b["players"]))
    if rating:
        rating["actual"] = actual.get(frozenset(picked))
    return ok({"season": season, "pool": pool, "picked": picked, "rating": rating,
               "best": best, "objective": objective, "shrink": bt.get("slope")})


def _lineup_backtest():
    from nbastats import matchup
    if not _has("lineups"):
        return {"n": 0}
    lu = q("SELECT season, group_id, min, net_rating FROM lineups WHERE min >= 200")
    imp = q("SELECT player_id, season, o_impact, d_impact FROM player_season_full "
            "WHERE o_impact IS NOT NULL AND d_impact IS NOT NULL")
    impact = {}
    for r in imp.itertuples(index=False):
        impact[(int(r.player_id), r.season)] = (float(r.o_impact), float(r.d_impact))
    return matchup.backtest_lineups(lu.to_dict("records"), impact)


@app.get("/api/analysis/lineup_backtest")
def a_lineup_backtest():
    return ok(cached("lineup_backtest", _lineup_backtest))


# ------------------------------------------------------------------ predictions

def _pred_season():
    s = request.args.get("season")
    if s:
        return s
    if not _has("pred_meta"):
        return None
    return q("SELECT max(season) s FROM pred_meta")["s"].iloc[0]


@app.get("/api/predict/meta")
def p_meta():
    if not _has("pred_meta"):
        return ok({"available": False})
    m = q("SELECT * FROM pred_meta ORDER BY season DESC")
    rows = m.to_dict("records")
    for r in rows:
        r["calibration"] = json.loads(r["calibration"])
        r["awards"] = json.loads(r["awards"])
    return ok({"available": True, "seasons": m["season"].tolist(), "meta": rows})


@app.get("/api/predict/teams")
def p_teams():
    season = _pred_season()
    df = q("SELECT * FROM pred_teams WHERE season=? ORDER BY wins_mean DESC", (season,))
    df["seed_dist"] = df["seed_dist"].map(json.loads)
    df["wins_hist"] = df["wins_hist"].map(json.loads)
    return ok({"season": season, "rows": df})


@app.get("/api/predict/players")
def p_players():
    season = _pred_season()
    return ok({"season": season,
               "rows": q("SELECT * FROM pred_players WHERE season=? ORDER BY war DESC", (season,))})


@app.get("/api/predict/awards")
def p_awards():
    season = _pred_season()
    return ok({"season": season, "rows": q("SELECT * FROM pred_awards WHERE season=?", (season,))})


@app.get("/api/predict/backtest")
def p_backtest():
    return ok({"seasons": q("SELECT * FROM pred_backtest ORDER BY season"),
               "teams": q("""SELECT b.*, t.team_abbr FROM pred_backtest_teams b
                             LEFT JOIN team_season_full t USING (season, team_id)""")})


# ------------------------------------------------------------------ static site

@app.get("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.get("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC, path)


@app.errorhandler(ValueError)
@app.errorhandler(KeyError)
def bad_request(e):
    return jsonify({"error": f"bad request: {e}"}), 400


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return send_from_directory(STATIC, "index.html")


@app.errorhandler(Exception)
def server_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    logging.getLogger("hoopslab").exception("unhandled error on %s", request.path)
    return jsonify({"error": "internal error"}), 500
