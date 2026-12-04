"""URL handling shared by Remote captioning and model discovery."""

from urllib.parse import urlsplit


def remote_completion_urls(addresses: str) -> list[str]:
    """Resolve the configured servers to OpenAI-compatible completion URLs."""
    urls = []
    for address in addresses.split(';'):
        address = address.strip()
        if not address:
            continue
        try:
            url = urlsplit(address)
        except ValueError:
            # Let the HTTP client surface a malformed address as a request error.
            urls.append(address)
            continue
        path = url.path.rstrip('/')
        if not path.endswith('/chat/completions'):
            if not path.endswith('/v1'):
                path += '/v1'
            path += '/chat/completions'
        urls.append(url._replace(path=path, fragment='').geturl())
    return urls


def first_model_catalog_url(addresses: str) -> str | None:
    """Return the model list URL on the first configured server."""
    endpoints = remote_completion_urls(addresses)
    if not endpoints:
        return None
    url = urlsplit(endpoints[0])
    if url.scheme not in ('http', 'https') or not url.hostname:
        raise ValueError('Enter a valid HTTP or HTTPS endpoint.')
    path = url.path.removesuffix('/chat/completions') + '/models'
    return url._replace(path=path).geturl()
