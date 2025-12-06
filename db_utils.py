import sqlite3
import os
from typing import Dict, List, Any


def set_up_database(db_name: str):
    """
    Create a connection & cursor to the SQLite database file in this folder.
    Enables foreign keys (good habit even in SQLite).
    """
    path = os.path.dirname(os.path.abspath(__file__))
    db_path = os.path.join(path, db_name)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;") 
    cur = conn.cursor()
    return cur, conn


def set_up_tables(cur, conn):
    """
    Create dimension and fact tables if they don't already exist.
    Schema is warehouse-style: dim_* tables + fact_* table.
    """

    # ---------- Dimension tables ----------

    cur.execute("""
        CREATE TABLE IF NOT EXISTS dim_player (
            player_id      INTEGER PRIMARY KEY,
            full_name      TEXT,
            first_name     TEXT,
            last_name      TEXT,
            height         TEXT,    -- e.g. '6-2'
            weight         INTEGER, -- lbs
            birthdate      TEXT,    -- e.g. '1988-03-14T00:00:00'
            country        TEXT,
            college        TEXT,
            position       TEXT,
            draft_year     INTEGER,
            draft_round    INTEGER,
            draft_number   INTEGER
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS dim_team (
            team_id      INTEGER PRIMARY KEY,
            team_abbrev  TEXT,
            team_name    TEXT,
            team_city    TEXT
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS dim_season (
            season_id   TEXT PRIMARY KEY, -- e.g. '2018-19'
            start_year  INTEGER,
            end_year    INTEGER
        );
    """)

    # ---------- Fact table (expanded stats) ----------

    cur.execute("""
        CREATE TABLE IF NOT EXISTS fact_player_season_stats (
            player_id              INTEGER,
            team_id                INTEGER,
            season_id              TEXT,
            age                    REAL,   -- age during that season

            gp                     REAL,
            gs                     REAL,
            minutes                REAL,
            fgm                    REAL,
            fga                    REAL,
            fg_pct                 REAL,
            fg3m                   REAL,
            fg3a                   REAL,
            fg3_pct                REAL,
            ftm                    REAL,
            fta                    REAL,
            ft_pct                 REAL,
            oreb                   REAL,
            dreb                   REAL,
            rebounds               REAL,
            assists                REAL,
            steals                 REAL,
            blocks                 REAL,
            tov                    REAL,
            pf                     REAL,
            points                 REAL,

            PRIMARY KEY (player_id, team_id, season_id),
            FOREIGN KEY (player_id) REFERENCES dim_player(player_id),
            FOREIGN KEY (team_id)   REFERENCES dim_team(team_id),
            FOREIGN KEY (season_id) REFERENCES dim_season(season_id)
        );
    """)

    # ---------- ETL state table ----------

    cur.execute("""
        CREATE TABLE IF NOT EXISTS etl_player_state (
            player_id        INTEGER PRIMARY KEY,
            last_status      TEXT,      -- 'pending', 'done', 'error'
            last_error       TEXT,
            last_team_id     INTEGER,
            last_team_abbrev TEXT
        );
    """)

    conn.commit()


# ---------- Dimension upserts ----------

def upsert_player_metadata(cur, conn, meta: Dict[str, Any]):
    """
    Insert or update a player row in dim_player.
    Uses INSERT OR REPLACE so you can re-run the pipeline and refresh metadata.
    """
    def safe_int(value):
        try:
            if value is None or value == "":
                return None
            return int(value)
        except (ValueError, TypeError):
            return None

    weight = safe_int(meta.get("weight"))
    draft_year = safe_int(meta.get("draft_year"))
    draft_round = safe_int(meta.get("draft_round"))
    draft_number = safe_int(meta.get("draft_number"))

    cur.execute(
        """
        INSERT OR REPLACE INTO dim_player (
            player_id, full_name, first_name, last_name,
            height, weight, birthdate, country, college,
            position, draft_year, draft_round, draft_number
        )
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            meta["player_id"],
            meta.get("full_name"),
            meta.get("first_name"),
            meta.get("last_name"),
            meta.get("height"),
            weight,
            meta.get("birthdate"),
            meta.get("country"),
            meta.get("college"),
            meta.get("position"),
            draft_year,
            draft_round,
            draft_number,
        ),
    )
    conn.commit()


def upsert_team(cur, conn, team_id: int, team_abbrev: str = None,
                team_name: str = None, team_city: str = None):
    """
    Insert or update a team row in dim_team.
    Uses ON CONFLICT to merge new info without blowing away existing fields.
    """
    cur.execute(
        """
        INSERT INTO dim_team (team_id, team_abbrev, team_name, team_city)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(team_id) DO UPDATE SET
            team_abbrev = COALESCE(excluded.team_abbrev, dim_team.team_abbrev),
            team_name   = COALESCE(excluded.team_name,   dim_team.team_name),
            team_city   = COALESCE(excluded.team_city,   dim_team.team_city);
        """,
        (team_id, team_abbrev, team_name, team_city),
    )
    conn.commit()


def upsert_season(cur, conn, season_id: str):
    """
    Insert a season into dim_season if not present.
    Assumes format like '2018-19'; if format is weird, start/end_year may be NULL.
    """
    try:
        start_year = int(season_id[0:4])
        end_year = start_year + 1
    except Exception:
        start_year = None
        end_year = None

    cur.execute(
        """
        INSERT OR IGNORE INTO dim_season (season_id, start_year, end_year)
        VALUES (?, ?, ?)
        """,
        (season_id, start_year, end_year),
    )
    conn.commit()


# ---------- Fact inserts ----------

def insert_player_season_stats(cur, conn, stats_rows: List[Dict[str, Any]]):
    """
    Insert many player-season-team rows into the fact table.

    stats_rows: list of dicts with keys like:
      player_id, team_id, season_id,
      age, gp, gs, minutes,
      fgm, fga, fg_pct,
      fg3m, fg3a, fg3_pct,
      ftm, fta, ft_pct,
      oreb, dreb, rebounds/REB,
      assists/AST, steals/STL, blocks/BLK,
      tov, pf, points/PTS

    NOTE: This is tolerant of partial rows – any missing fields
    just become NULL. That lets your current code (which only
    passes minutes/points/rebounds/etc.) keep working now, while
    allowing you to add more stats later.
    """
    if not stats_rows:
        return

    rows = []
    for s in stats_rows:
        rows.append(
            (
                s["player_id"],
                s["team_id"],
                s["season_id"],
                s.get("age"),

                # These may be missing for now – that's fine
                s.get("gp"),
                s.get("gs"),
                s.get("minutes"),
                s.get("fgm"),
                s.get("fga"),
                # prefer explicit fg_pct, fall back to field_goal_percentage
                s.get("fg_pct", s.get("field_goal_percentage")),
                s.get("fg3m"),
                s.get("fg3a"),
                s.get("fg3_pct", s.get("three_percentage")),
                s.get("ftm"),
                s.get("fta"),
                s.get("ft_pct"),
                s.get("oreb"),
                s.get("dreb"),

                # rebounds / assists / steals / blocks
                s.get("rebounds", s.get("reb")),
                s.get("assists", s.get("ast")),
                s.get("steals", s.get("stl")),
                s.get("blocks", s.get("blk")),

                s.get("tov"),
                s.get("pf"),

                # prefer points, fall back to pts
                s.get("points", s.get("pts")),
            )
        )

    cur.executemany(
        """
        INSERT OR REPLACE INTO fact_player_season_stats (
            player_id, team_id, season_id,
            age,
            gp, gs, minutes,
            fgm, fga, fg_pct,
            fg3m, fg3a, fg3_pct,
            ftm, fta, ft_pct,
            oreb, dreb, rebounds,
            assists, steals, blocks,
            tov, pf, points
        )
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    conn.commit()


# ---------- ETL state helpers ----------

def mark_player_status(
    cur,
    conn,
    player_id: int,
    status: str,
    error: str | None = None,
    team_id: int | None = None,
    team_abbrev: str | None = None,
):
    """
    Record ETL status for a player: 'pending', 'done', or 'error',
    plus the last team context.
    """
    cur.execute(
        """
        INSERT INTO etl_player_state (
            player_id, last_status, last_error, last_team_id, last_team_abbrev
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(player_id) DO UPDATE SET
            last_status      = excluded.last_status,
            last_error       = excluded.last_error,
            last_team_id     = excluded.last_team_id,
            last_team_abbrev = excluded.last_team_abbrev;
        """,
        (player_id, status, error, team_id, team_abbrev),
    )
    conn.commit()


def is_player_done(cur, player_id: int) -> bool:
    """
    Return True if this player has last_status = 'done'.
    """
    row = cur.execute(
        "SELECT last_status FROM etl_player_state WHERE player_id = ?",
        (player_id,),
    ).fetchone()
    return row is not None and row[0] == "done"
