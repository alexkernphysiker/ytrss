import os
import requests
from config import get_config
from proxy_http import request_with_proxies

def shorten_url(long_url: str) -> str:
    cfg = get_config()
    response = request_with_proxies(
        "https://api.tinyurl.com/create", cfg.get("proxies-rss"), method="POST",
        headers={
            "Authorization": f"Bearer {cfg.get('tinyurl_key', '')}",
            "Accept": "application/json",
        },
        json={
            "url": long_url,
            "domain": "tinyurl.com",
        },
        timeout=30,
    )
    return response.json()["data"]["tiny_url"]

def get_share_url(fn: str, force = False) -> str:
    config = get_config()
    url_path = "yt-video/"+fn + ".url"
    if os.path.exists(url_path):
        with open(url_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    if not force:
        return None
    short_url = None
    if config.get("tinyurl_key"):
        try:
            short_url = shorten_url(f"{config['url_link']}/read/{fn}")
            if short_url:
                with open(url_path, "w", encoding="utf-8") as f:
                    f.write(short_url)
        except Exception as e:
            print(f"Error shortening URL: {e}")
    return short_url