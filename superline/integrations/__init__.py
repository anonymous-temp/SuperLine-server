"""Integration adapters (C1 memory, C2 frontier, C3 matching). See docs/contracts/07-integrations.md."""
from .base import get_frontier, get_matching, get_memory  # noqa: F401


def routes():
    return []


def init():
    from ..app import register_startup, register_shutdown
    from ..tools import trials
    from .frontier import poll_loop
    from .trials_v2.refresh import loop as trial_refresh_loop
    trials.install_hooks()
    register_startup(trials.startup)
    register_startup(trial_refresh_loop)
    register_startup(poll_loop)
    register_shutdown(shutdown)


async def shutdown():
    from . import base, frontier
    from ..tools import memory
    await memory.close_context_cache()
    await base.close_adapters()
    memory._CACHE.clear()
    frontier._interest_cache.clear()
    frontier._busy.clear()
