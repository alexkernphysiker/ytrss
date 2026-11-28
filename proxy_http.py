"""Try configured proxy routes in order until an HTTP request succeeds."""
import requests
from config import normalize_proxy_list


def request_with_proxies(url, proxies=None, *, method="GET", session=None, **kwargs):
    """Return the first successful HTTP response, or raise the last error.

    Each route is a Requests proxy dictionary; {} means a direct connection.
    Request errors and non-2xx statuses advance to the next route. A successful
    HTTP response ends the attempts; callers handle its content independently.
    """
    client = session if session is not None else requests
    request = getattr(client, method.lower())
    last_error = None
    for proxy in normalize_proxy_list(proxies):
        response = None
        try:
            if not isinstance(proxy, dict):
                raise TypeError("Each proxy entry must be a dictionary.")
            # An explicit route must not inherit a proxy from the environment.
            fallback = proxy.get("all", "")
            options = {"http": fallback, "https": fallback, "all": ""}
            options.update(proxy)
            response = request(url, proxies=options, **kwargs)
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            if not 200 <= response.status_code < 300:
                raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
            return response
        except Exception as error:
            last_error = error
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
    raise last_error
