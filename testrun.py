import requests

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

url = "https://stats.nba.com/stats/leaguedashplayerstats"
params = {
    "Season": "2023-24",
    "SeasonType": "Regular Season",
    "PerMode": "PerGame",
}

session = requests.Session()
session.trust_env = False   # ← ignore HTTP(S)_PROXY env vars

r = session.get(url, headers=NBA_HEADERS, params=params, timeout=20)
print("Status:", r.status_code)
print("First 300 chars:", r.text[:300])
