# podcast_search.py
import requests
from typing import List, Tuple
from time import monotonic
from config import get_config
from proxy_http import request_with_proxies

def search_podcast_itunes_api(query: str) -> List[Tuple[str, str, str]]:
    url = "https://itunes.apple.com/search"
    params = {
        "term": query,
        "entity": "podcast",
    }
    
    try:
        response = request_with_proxies(url, get_config().get("proxies-rss"), params=params, timeout=10)
        data = response.json()
        results = []
        for item in data.get("results", []):
            title = item.get("collectionName")
            feed_url = item.get("feedUrl")
            description = item.get("collectionExplicitness")
            link = item.get("collectionViewUrl")
            if title and feed_url:
                results.append((title, feed_url, description, link))
        return results
    except requests.exceptions.RequestException as e:
        print(f"iTunes API connection error: {e}")
        return []
    except ValueError:
        print("Could not parse the response (expected JSON).")
        return []

def search_podcast_index_api(query: str) -> List[Tuple[str, str, str, str]]:
    url = "https://api.podcastindex.org/search"
    params = {"term": query}
    headers = {"User-Agent": get_config()["headers"]["User-Agent"]}

    try:
        response = request_with_proxies(url, get_config().get("proxies-rss"), params=params, headers=headers, timeout=10)
        data = response.json()
        results = []
        for item in data.get("results", []):
            title = item.get("collectionName")
            feed_url = item.get("feedUrl")
            description = item.get("collectionExplicitness") or ""
            link = item.get("collectionViewUrl") or ""
            if title and feed_url:
                results.append((title, feed_url, description, link))
        return results
    except requests.exceptions.RequestException as e:
        print(f"Podcast Index API connection error: {e}")
        return []
    except ValueError:
        print("Could not parse the Podcast Index response (expected JSON).")
        return []


def search_rss_feeds(query: str) -> List[Tuple[str, str, str, str]]:
    url = "https://api.feedly.com/v3/search/feeds"

    params = {
        "query": query,
        "count": 20,
    }

    try:
        response = request_with_proxies(url, get_config().get("proxies-rss"), params=params, timeout=10)

        results = []

        for item in response.json().get("results", []):
            title = item.get("title")
            feed_id = item.get("feedId", "")
            website = item.get("website", "")

            feed_url = (
                feed_id.removeprefix("feed/")
                if feed_id.startswith("feed/")
                else ""
            )

            if title and feed_url:
                results.append((
                    title,
                    feed_url,
                    "",        # The description may be absent.
                    website,
                ))

        return results

    except (requests.RequestException, ValueError) as e:
        print(f"RSS search error: {e}")
        return []

def search_youtube_channel_api(query: str, api_key: str = "YOUR_YOUTUBE_API_KEY") -> List[Tuple[str, str, str]]:
    """
    Find channel IDs using the official YouTube Data API v3.
    Requires a Google Cloud API key.
    """
    url = "https://www.googleapis.com/youtube/v3/search"
    params = {
        "part": "snippet",
        "type": "channel",
        "q": query,
        "key": api_key,
        "maxResults": 5
    }
    
    try:
        response = request_with_proxies(url, get_config().get("proxies-youtube"), params=params, timeout=10)
        data = response.json()
        
        results = []
        for item in data.get("items", []):
            title = item.get("snippet", {}).get("channelTitle")
            channel_id = item.get("snippet", {}).get("channelId")
            description = item.get("snippet", {}).get("description", "")
            # Return the name and the plain channel ID.
            if title and channel_id:
                results.append((title, channel_id, description))
                
        return results
    except Exception as e:
        print(f"YouTube API error: {e}")
        return []

def search_youtube_playlist_api(query: str, api_key: str = "YOUR_YOUTUBE_API_KEY") -> List[Tuple[str, str, str]]:
    """
    Find playlist IDs using the official YouTube Data API v3.
    Requires a Google Cloud API key.
    """
    url = "https://www.googleapis.com/youtube/v3/search"
    params = {
        "part": "snippet",
        "type": "playlist",  # Search for playlists.
        "q": query,
        "key": api_key,
        "maxResults": 5
    }
    
    try:
        response = request_with_proxies(url, get_config().get("proxies-youtube"), params=params, timeout=10)
        data = response.json()
        
        results = []
        for item in data.get("items", []):
            title = item.get("snippet", {}).get("title")
            playlist_id = item.get("id", {}).get("playlistId")
            channel_name = item.get("snippet", {}).get("channelTitle")
            description = item.get("snippet", {}).get("description", "")
            if title and playlist_id:
                results.append((title, playlist_id, f"Playlist in [{channel_name}]: {description}"))
                
        return results
    except Exception as e:
        print(f"YouTube API error: {e}")
        return []

_YOUTUBE_DESCRIPTION_CACHE = {}
_YOUTUBE_DESCRIPTION_TTL = 6 * 60 * 60
_YOUTUBE_DESCRIPTION_RETRY_TTL = 10 * 60


def get_youtube_source_description_api(source_id: str, *, playlist=False):
    """Read a full channel/playlist description using the configured search key.

    Cache successful metadata for six hours and unavailable metadata for ten
    minutes. None means unavailable; an empty string is an explicitly empty
    description and must not resurrect an older description.
    """
    cfg = get_config()
    api_key = cfg.get("google_search_api_key")
    if not api_key or not isinstance(source_id, str) or not source_id:
        return None
    resource = "playlists" if playlist else "channels"
    cache_key = (resource, source_id)
    cached = _YOUTUBE_DESCRIPTION_CACHE.get(cache_key)
    if cached is not None and cached[0] > monotonic():
        return cached[1]
    params = {
        "part": "snippet",
        "id": source_id,
        "fields": "items(id,snippet(description))",
        "key": api_key,
    }
    try:
        response = request_with_proxies(
            "https://www.googleapis.com/youtube/v3/" + resource,
            cfg.get("proxies-youtube"), params=params, timeout=10,
        )
        data = response.json()
        for item in data.get("items", []):
            if item.get("id") != source_id:
                continue
            description = item.get("snippet", {}).get("description")
            if isinstance(description, str):
                _YOUTUBE_DESCRIPTION_CACHE[cache_key] = (
                    monotonic() + _YOUTUBE_DESCRIPTION_TTL, description)
                return description
    except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
        # Request exception messages can contain the API key in the URL.
        print(f"YouTube source description unavailable ({type(error).__name__}).")
    _YOUTUBE_DESCRIPTION_CACHE[cache_key] = (
        monotonic() + _YOUTUBE_DESCRIPTION_RETRY_TTL, None)
    return None
