"""``CROS-Agent.exe`` / ``python -m cros.agent``: make a maker's videos on this PC."""

from __future__ import annotations

import argparse
import signal
import sys
import threading

from cros.agent import config as agent_config
from cros.agent.executor import Executor
from cros.agent.loop import Agent
from cros.agent.storage import HttpStorage


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="CROS-Agent",
        description=(
            "Makes the videos of the campaigns you make, on this PC. Start it, leave the "
            "window open, and the dashboard sends it the work."
        ),
    )
    parser.add_argument("--server", help="the dashboard link, if it changed")
    parser.add_argument("--key", help="this PC's key, if you made a new one")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = agent_config.resolve(server=args.server, key=args.key)
    tools = agent_config.tools()
    storage = HttpStorage(settings.server, settings.key, agent_config.cache_dir())
    agent = Agent(settings, Executor(storage, tools))
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print(f"CROS-Agent - connecting to {settings.server} ... (Ctrl+C to stop)")
    agent.run_forever(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
