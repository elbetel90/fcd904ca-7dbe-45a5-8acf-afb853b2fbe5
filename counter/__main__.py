"""Run the Larkspur Pantry delivery app with ``python -m counter``."""

from __future__ import annotations

import logging
import sys

from .env import ConfigurationError, load_settings
from .server import create_server
from .store import Store
from .world import WorldClient, WorldError


class UnconfiguredWorld:
    def call(self, name, args):
        raise WorldError("WORLD_MCP_URL is not configured")


def main():
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        settings = load_settings()
        store = Store(settings.app_state_dir / "state.sqlite3")
        world = (WorldClient(settings.world_mcp_url, settings.app_token)
                 if settings.world_mcp_url else UnconfiguredWorld())
        server = create_server(settings, world, store)
    except (ConfigurationError, RuntimeError, OSError) as exc:
        logging.getLogger("counter").error("startup refused: %s", exc)
        return 1

    print("BIND=%s" % settings.bind, flush=True)
    print("PORT=%s" % server.server_address[1], flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
