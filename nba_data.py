import time
import logging
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Any

from nba_api.stats.static import teams as static_teams

from extract import (
    get_team_players_with_full_metadata,
    get_player_career_seasons,
)

from db_utils import (
    set_up_database,
    set_up_tables,
    upsert_player_metadata,
    upsert_team,
    upsert_season,
    insert_player_season_stats,
    mark_player_status,
    is_player_done,
)

# THIS IS THE MAIN FUNCTION TO RUN TO LOAD DB

LOGGER_NAME = "nba_etl"
logger = logging.getLogger(LOGGER_NAME)


def setup_logger(log_file: str = "nba_etl.log") -> None:
    """
    Configure logging to write both to stdout and to a log file.

    Log format includes timestamp, level, and message.
    """
    if logger.handlers:
        # Already configured (avoid duplicate handlers if re-imported)
        return

    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(formatter)

    # File handler
    fh = logging.FileHandler(log_file)
    fh.setLevel(logging.INFO)
    fh.setFormatter(formatter)

    logger.addHandler(ch)
    logger.addHandler(fh)


# --------------------------------------------------------------------
# Progress reporting
# --------------------------------------------------------------------

def log_progress(cur) -> None:
    """
    Log a simple progress summary:
      - total players in etl_player_state
      - counts by status (done/error/other)
      - number of fact rows loaded
    """
    try:
        # Overall counts by status
        rows = cur.execute(
            """
            SELECT last_status, COUNT(*)
            FROM etl_player_state
            GROUP BY last_status
            """
        ).fetchall()

        status_counts = {row[0] if row[0] is not None else "NULL": row[1] for row in rows}
        total_players = sum(status_counts.values())

        logger.info("==== ETL Progress Summary ====")
        logger.info(f"Total players tracked in etl_player_state: {total_players}")
        for status, count in status_counts.items():
            logger.info(f"  {status}: {count}")

        # Fact table size
        fact_count_row = cur.execute(
            "SELECT COUNT(*) FROM fact_player_season_stats"
        ).fetchone()
        fact_count = fact_count_row[0] if fact_count_row else 0
        logger.info(f"Total fact_player_season_stats rows: {fact_count}")
        logger.info("================================")

    except Exception as e:
        logger.error(f"Failed to compute progress summary: {e}")


# --------------------------------------------------------------------
# Core ETL functions
# --------------------------------------------------------------------

def fetch_player_package(meta: Dict[str, Any]) -> Dict[str, Any]:
    """
    Runs in worker threads.
    Does NOT touch the database.
    Only calls NBA APIs and bundles the result.
    """
    player_id = meta["player_id"]
    try:
        time.sleep(0.6 + random.random() * 0.2)  # 0.6–0.8 seconds
        seasons = get_player_career_seasons(player_id)
        return {
            "meta": meta,
            "seasons": seasons,
            "error": None,
        }
    except Exception as e:
        return {
            "meta": meta,
            "seasons": [],
            "error": str(e),
        }


def load_team(cur, conn, team_id: int, max_workers: int = 1):
    """
    Load one team's players & stats, with API work done in parallel and DB writes
    done in the main thread.

    max_workers controls how much we hammer the NBA API at once.
    """
    players = get_team_players_with_full_metadata(team_id)
    if not players:
        logger.info(f"No players found for team {team_id}")
        return

    logger.info(f"Found {len(players)} players for team_id={team_id}")

    # --- Step 1: fetch all player packages in parallel (API only, no DB) ---
    packages: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_player = {
            executor.submit(fetch_player_package, meta): meta
            for meta in players
        }

        for future in as_completed(future_to_player):
            pkg = future.result()
            packages.append(pkg)

    # --- Step 2: write results to DB sequentially ---
    for pkg in packages:
        meta = pkg["meta"]
        player_id = meta["player_id"]
        full_name = meta.get("full_name") or "Unknown"

        # Skip if already fully processed in a previous run
        if is_player_done(cur, player_id):
            logger.info(f"  Skipping {full_name} ({player_id}) - already done")
            continue

        # If fetch failed, record error and move on
        if pkg["error"]:
            logger.error(f"  [ERROR] Skipping stats for {full_name} ({player_id}): {pkg['error']}")
            upsert_player_metadata(cur, conn, meta)
            mark_player_status(
                cur,
                conn,
                player_id,
                "error",
                pkg["error"],
                team_id=meta.get("team_id"),
                team_abbrev=meta.get("team_abbrev"),
            )
            continue

        seasons = pkg["seasons"]
        logger.info(f"  Processing player {full_name} ({player_id}) with {len(seasons)} seasons")

        try:
            # 1) Upsert player metadata
            upsert_player_metadata(cur, conn, meta)

            # 2) Upsert current team (from metadata)
            if meta.get("team_id"):
                upsert_team(
                    cur,
                    conn,
                    team_id=meta["team_id"],
                    team_abbrev=meta.get("team_abbrev"),
                    team_name=meta.get("team_name"),
                    team_city=meta.get("team_city"),
                )

            # 3) Prepare fact rows & upsert teams/seasons
            fact_rows = []
            for s in seasons:
                # --- Resolve bogus or missing team_id (e.g. 0) using metadata fallback ---
                resolved_team_id = s.get("team_id")
                resolved_team_abbrev = s.get("team_abbrev")

                if not resolved_team_id or resolved_team_id == 0:
                    if meta.get("team_id"):
                        resolved_team_id = meta["team_id"]
                    if meta.get("team_abbrev"):
                        resolved_team_abbrev = meta["team_abbrev"]

                # Upsert team with resolved team info
                if resolved_team_id:
                    upsert_team(
                        cur,
                        conn,
                        team_id=resolved_team_id,
                        team_abbrev=resolved_team_abbrev,
                    )

                # Upsert season
                upsert_season(cur, conn, s["season_id"])

                fact_rows.append(
                {
                    "player_id": s["player_id"],
                    "team_id": resolved_team_id,
                    "season_id": s["season_id"],
                    "age": s.get("age"),
                    "gp": s["gp"],
                    "gs": s["gs"],
                    "minutes": s["minutes"],
                    "fgm": s["fgm"],
                    "fga": s["fga"],
                    "fg3m": s["fg3m"],
                    "fg3a": s["fg3a"],
                    "ftm": s["ftm"],
                    "fta": s["fta"],
                    "ft_pct": s["ft_pct"],
                    "oreb": s["oreb"],
                    "dreb": s["dreb"],
                    "rebounds": s["rebounds"],
                    "assists": s["assists"],
                    "steals": s["steals"],
                    "blocks": s["blocks"],
                    "tov": s["tov"],
                    "pf": s["pf"],
                    "field_goal_percentage": s["field_goal_percentage"],
                    "three_percentage": s["three_percentage"],
                    "points": s["points"],
                }
            )


            insert_player_season_stats(cur, conn, fact_rows)

            # Mark this player as fully processed
            mark_player_status(
                cur,
                conn,
                player_id,
                "done",
                None,
                team_id=meta.get("team_id"),
                team_abbrev=meta.get("team_abbrev"),
            )

        except Exception as e:
            err_msg = str(e)
            logger.error(f"  [ERROR] Processing {full_name} ({player_id}): {err_msg}")
            mark_player_status(
                cur,
                conn,
                player_id,
                "error",
                err_msg,
                team_id=meta.get("team_id"),
                team_abbrev=meta.get("team_abbrev"),
            )

    logger.info(f"Finished team {team_id}, cooling down...")
    time.sleep(1)


def preload_teams(cur, conn):
    """
    Optional but recommended: pre-populate dim_team with static metadata
    for all NBA teams using nba_api.stats.static.teams.
    """
    nba_teams = static_teams.get_teams()
    for t in nba_teams:
        upsert_team(
            cur,
            conn,
            team_id=t["id"],
            team_abbrev=t["abbreviation"],
            team_name=t["full_name"],
            team_city=t["city"],
        )


def get_all_team_ids() -> List[int]:
    """
    Use nba_api.stats.static.teams to retrieve all NBA teams,
    and return a sorted list of team IDs.
    """
    all_teams = static_teams.get_teams()  # list of dicts
    team_ids = sorted(t["id"] for t in all_teams)
    return team_ids


def main():
    setup_logger()  # make sure logger is ready

    logger.info("=== NBA ETL job starting ===")
    cur, conn = set_up_database("stats.db")
    set_up_tables(cur, conn)
    preload_teams(cur, conn)

    team_ids: List[int] = get_all_team_ids()
    logger.info(f"Will load data for {len(team_ids)} teams.")

    try:
        for tid in team_ids:
            logger.info(f"\n=== Loading team {tid} ===")
            try:
                load_team(cur, conn, tid, max_workers=1)
            except Exception as e:
                # Don't crash whole ETL if one team fails
                logger.error(f"[TEAM ERROR] Failed to load team {tid}: {e}")

        # Final progress report after all teams attempted
        log_progress(cur)
        logger.info("=== NBA ETL job finished successfully ===")

    except Exception as e:
        # Any unexpected fatal exception gets logged and a progress snapshot is written
        logger.error(f"[FATAL] Unhandled exception in main: {e}")
        log_progress(cur)
        raise

    finally:
        conn.close()
        logger.info("Database connection closed.")


if __name__ == "__main__":
    main()
