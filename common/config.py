"""Reading settings from the environment."""

import os


def require_env(name: str) -> str:
    """Read a required setting from the environment, or stop with a clear error."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value



def plain_http_allowed(hostname: str | None) -> bool:
    """May this host be reached over plain http instead of https?

    Yes for this machine, also as seen from inside a Docker container (host.docker.internal).
    Also yes for hosts listed in TRUSTED_HTTP_HOSTS, which is meant for a private network such
    as the one Docker Compose creates between containers.
    """
    trusted = {h.strip() for h in os.environ.get("TRUSTED_HTTP_HOSTS", "").split(",") if h.strip()}
    return hostname in {"127.0.0.1", "localhost", "::1", "host.docker.internal"} | trusted
