"""The worker that refreshes the inventories sends SIGHUP to the master (InventoryManager._replace_workers): the master
loads the result, then gunicorn replaces the workers, which finish their current requests first."""
preload_app = True


def when_ready(server):
    from speasy_proxy.backend import inventory_updater
    inventory_updater.gunicorn_master_pid = server.pid


def on_reload(server):
    from speasy_proxy import reload_inventories
    reload_inventories()
