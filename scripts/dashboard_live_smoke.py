"""Run the local Dashboard against persisted projections for browser evidence."""

from pathlib import Path
from threading import Event

from jarvis.dashboard import DashboardBackend, ObservabilityHub
from jarvis.dashboard.projection import DashboardProjectionEngine
from jarvis.dashboard.projection_repository import SQLiteDashboardProjectionRepository
from jarvis.plugins import PluginLoader


def main():
    repository = SQLiteDashboardProjectionRepository(Path("data/jarvis_memory.db"))
    engine = DashboardProjectionEngine(repository)
    plugins = PluginLoader((Path("plugins/installed"),), include_builtins=False).load()
    hub = ObservabilityHub()
    hub.runtime.update({"runtime_state": "Idle", "planner": "idle", "turn_busy": False})
    server = DashboardBackend(
        hub=hub,
        plugin_registry=plugins,
        projection_repository=repository,
        projection_engine=engine,
        host="127.0.0.1",
        port=8765,
    ).start()
    print(server.url, flush=True)
    try:
        Event().wait()
    except KeyboardInterrupt:
        server.stop()


if __name__ == "__main__":
    main()
