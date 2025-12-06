import time
from typing import Dict, List, Any

import requests
from nba_api.stats.library.http import NBAStatsHTTP

from nba_api.stats.endpoints import (
    commonteamroster,
    playercareerstats,
    commonplayerinfo,
)

# ----------------------------
# Custom headers for stats.nba.com
# ----------------------------
NBA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Connection": "keep-alive",
    "x-nba-stats-origin": "stats",
    "x-nba-stats-token": "true",
}



def build_full_player_metadata_from_roster_row(row: List[Any]) -> Dict[str, Any]:
    """
    Combine metadata from a CommonTeamRoster row with additional fields
    from CommonPlayerInfo (country, draft info, better name fields, etc.).

    Roster row structure (CommonTeamRoster):
    [0]  TeamID
    [1]  SEASON
    [2]  LeagueID
    [3]  PLAYER        (full name)
    [4]  NICKNAME      (often first name)
    [5]  PLAYER_SLUG
    [6]  NUM           (jersey)
    [7]  POSITION
    [8]  HEIGHT        (e.g. '6-8')
    [9]  WEIGHT        (e.g. '205')
    [10] BIRTH_DATE    (e.g. 'JAN 09, 2003')
    [11] AGE
    [12] EXP           (years experience)
    [13] SCHOOL        (college)
    [14] PLAYER_ID     (PERSON_ID)
    [15] HOW_ACQUIRED
    """
    # ---- Base metadata from roster row ----
    team_id = row[0]
    full_name_roster = row[3]
    first_name_roster = row[4]
    height_roster = row[8]
    weight_roster = row[9]
    birthdate_roster = row[10]
    college_roster = row[13]
    position_roster = row[7]
    player_id = row[14]

    # Try a naive last_name from full name if possible
    last_name_guess = None
    if isinstance(full_name_roster, str) and " " in full_name_roster:
        last_name_guess = full_name_roster.split(" ", 1)[1]

    # Start with roster-based dict (acts as a fallback)
    meta: Dict[str, Any] = {
        "player_id": player_id,
        "full_name": full_name_roster,
        "first_name": first_name_roster,
        "last_name": last_name_guess,
        "height": height_roster,
        "weight": weight_roster,
        "birthdate": birthdate_roster,
        "country": None,   # to be filled by CommonPlayerInfo
        "college": college_roster,
        "position": position_roster,
        "draft_year": None,
        "draft_round": None,
        "draft_number": None,
        "team_id": team_id,
        "team_abbrev": None,
        "team_name": None,
        "team_city": None,
    }

    # ---- Supplement with CommonPlayerInfo ----
    try:
        info = commonplayerinfo.CommonPlayerInfo(
            player_id=player_id,
            headers=NBA_HEADERS,
            timeout=60,
        ).get_dict()        
        result = info["resultSets"][0]
        headers = result["headers"]
        data_row = result["rowSet"][0]
        data = dict(zip(headers, data_row))

        # Use CommonPlayerInfo as the source of truth where available
        meta["player_id"] = data.get("PERSON_ID", meta["player_id"])
        meta["first_name"] = data.get("FIRST_NAME", meta["first_name"])
        meta["last_name"] = data.get("LAST_NAME", meta["last_name"])
        meta["full_name"] = data.get("DISPLAY_FIRST_LAST", meta["full_name"])
        meta["height"] = data.get("HEIGHT", meta["height"])
        meta["weight"] = data.get("WEIGHT", meta["weight"])
        meta["birthdate"] = data.get("BIRTHDATE", meta["birthdate"])
        meta["country"] = data.get("COUNTRY", meta["country"])
        meta["college"] = data.get("SCHOOL", meta["college"])
        meta["position"] = data.get("POSITION", meta["position"])
        meta["draft_year"] = data.get("DRAFT_YEAR", meta["draft_year"])
        meta["draft_round"] = data.get("DRAFT_ROUND", meta["draft_round"])
        meta["draft_number"] = data.get("DRAFT_NUMBER", meta["draft_number"])

        # Team info from CommonPlayerInfo
        meta["team_id"] = data.get("TEAM_ID", meta["team_id"])
        meta["team_abbrev"] = data.get("TEAM_ABBREVIATION", meta["team_abbrev"])
        meta["team_name"] = data.get("TEAM_NAME", meta["team_name"])
        meta["team_city"] = data.get("TEAM_CITY", meta["team_city"])

    except Exception:
        # If CommonPlayerInfo fails, we just return the roster-based metadata
        pass

    return meta


def get_team_players_with_full_metadata(
    team_id: int,
    max_retries: int = 5,
    backoff_seconds: int = 5,
) -> List[Dict[str, Any]]:
    """
    Call NBA API to get the current roster for a team and return
    a list of fully-enriched player metadata dicts by merging
    CommonTeamRoster + CommonPlayerInfo.

    Retries on timeouts with exponential backoff.
    """
    last_error: Exception | None = None

    for attempt in range(max_retries):
        try:
            roster = commonteamroster.CommonTeamRoster(
                team_id=team_id,
                headers=NBA_HEADERS,
                timeout=60,   
            ).get_dict()            
            rows = roster["resultSets"][0]["rowSet"]
            players: List[Dict[str, Any]] = []
            for row in rows:
                meta = build_full_player_metadata_from_roster_row(row)
                players.append(meta)

            return players

        except requests.exceptions.ReadTimeout as e:
            last_error = e
            sleep_time = backoff_seconds * (attempt + 1)
            print(
                f"[TIMEOUT] Team {team_id} roster request timed out "
                f"(attempt {attempt+1}/{max_retries}). Retrying in {sleep_time}s..."
            )
            time.sleep(sleep_time)

        except requests.exceptions.RequestException as e:
            last_error = e
            print(f"[ERROR] Network error for team {team_id}: {e}")
            break

        except Exception as e:
            last_error = e
            print(f"[ERROR] Unexpected error fetching roster for team {team_id}: {e}")
            break

    # If we reach here, all retries failed
    raise RuntimeError(f"Failed to fetch roster for team {team_id}: {last_error}")


def get_player_career_seasons(player_id: int) -> List[Dict[str, Any]]:
    """
    Call NBA API to get career per-season stats for a player.
    Returns a list of dicts with stats and team info.

    - Uses API-provided headers (no hard-coded column order).
    - Returns [] cleanly if there is no data for the player.
    """
    try:
        resp = playercareerstats.PlayerCareerStats(
        player_id=player_id,
        per_mode36="PerGame",
        headers=NBA_HEADERS,
        timeout=60,
        ).get_dict()

    except requests.exceptions.RequestException as e:
        # Network / API error – let caller decide how to treat this
        # (your fetch_player_package already catches generic Exception)
        raise e

    # Some safety: resultSets may be missing or empty
    result_sets = resp.get("resultSets") or []
    if not result_sets:
        return []

    result = result_sets[0]
    headers = result.get("headers") or []
    rows = result.get("rowSet") or []

    # If there are no headers or no rows, treat as "no stats yet"
    if not headers or not rows:
        return []

    # Map header name -> index
    idx = {name: i for i, name in enumerate(headers)}

    def get_val(row: List[Any], col: str, default: Any = None) -> Any:
        """
        Safe accessor: return row[idx[col]] if present, else default.
        """
        i = idx.get(col)
        if i is None or i >= len(row):
            return default
        return row[i]

    seasons: List[Dict[str, Any]] = []

    for row in rows:
        seasons.append(
            {
                # Core IDs
                "player_id":       get_val(row, "PLAYER_ID"),
                "season_id":       get_val(row, "SEASON_ID"),
                "team_id":         get_val(row, "TEAM_ID"),

                # TEAM abbrev can be named TEAM or TEAM_ABBREVIATION depending on endpoint
                "team_abbrev":     get_val(row, "TEAM_ABBREVIATION", get_val(row, "TEAM")),

                # Core metadata
                "age":             get_val(row, "PLAYER_AGE"),
                "league_id":       get_val(row, "LEAGUE_ID"),

                # Full stat set
                "gp":              get_val(row, "GP"),
                "gs":              get_val(row, "GS"),
                "minutes":         get_val(row, "MIN"),
                "fgm":             get_val(row, "FGM"),
                "fga":             get_val(row, "FGA"),
                "fg3m":            get_val(row, "FG3M"),
                "fg3a":            get_val(row, "FG3A"),
                "ftm":             get_val(row, "FTM"),
                "fta":             get_val(row, "FTA"),
                "ft_pct":          get_val(row, "FT_PCT"),
                "oreb":            get_val(row, "OREB"),
                "dreb":            get_val(row, "DREB"),
                "rebounds":        get_val(row, "REB"),
                "assists":         get_val(row, "AST"),
                "steals":          get_val(row, "STL"),
                "blocks":          get_val(row, "BLK"),
                "tov":             get_val(row, "TOV"),
                "pf":              get_val(row, "PF"),
                "points":          get_val(row, "PTS"),

                # Convenience / backwards-compatible names
                "field_goal_percentage": get_val(row, "FG_PCT"),
                "three_percentage":      get_val(row, "FG3_PCT"),
            }
        )

    return seasons

