"""Check the dedicated downloader's network from inside its container."""

import http.client
import os
import socket
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener


def require_policy_denial(status: int, reason: str) -> None:
    if status != 407 or "egress proxying is denied" not in reason.casefold():
        raise RuntimeError(f"Expected a Smokescreen policy denial, got HTTP {status}.")


def main():
    proxy = os.environ["HTTPS_PROXY"]
    through_proxy = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
    for url in ("http://example.com/", "https://example.com/"):
        with through_proxy.open(url, timeout=15) as response:
            if response.status != 200:
                raise RuntimeError(f"Unexpected public response: HTTP {response.status}")

    try:
        # A numeric address also checks the route when direct DNS is unavailable.
        with socket.create_connection(("1.1.1.1", 443), timeout=4):
            raise RuntimeError("The downloader has a direct public route.")
    except OSError:
        pass

    try:
        through_proxy.open("http://web-egress:4750/", timeout=8).close()
    except HTTPError as error:
        require_policy_denial(error.code, error.headers.get("X-Smokescreen-Error", ""))
    except URLError as error:
        raise RuntimeError("The proxy did not explicitly refuse the internal address.") from error
    else:
        raise RuntimeError("The proxy accepted its private service address.")

    connection = http.client.HTTPConnection("web-egress", 4750, timeout=8)
    try:
        connection.request("CONNECT", "web-egress:443", headers={"Host": "web-egress:443"})
        with connection.getresponse() as response:
            require_policy_denial(response.status, response.getheader("X-Smokescreen-Error", ""))
    finally:
        connection.close()
    print("Public HTTP(S) works through the proxy. Direct and private connections are blocked.")


if __name__ == "__main__":
    main()
