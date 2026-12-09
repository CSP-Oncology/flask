""" Background refresh: keeps the news (model/news.py) and In the Media (model/media.py) up to date on a timer

Each server process starts one thread, but only one of them does the work: the one holding
refresh.lock. If that process stops, the lock frees and another takes over. (Production runs
several gunicorn workers; without this each would search the same sites and save the same stories.)
The lock and status files sit next to the database, in instance/volumes/.
"""
import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager

from __init__ import app


FOLDER = os.path.join(app.instance_path, 'volumes')
RETRY_SECONDS = 300  # after a failed sync, try again sooner than the usual wait


@contextmanager
def only_one(name, wait=True):
    """
    Hold <name>.lock, so one thread of one process is in here at a time.
    Gives True when held; with wait=False, False when something else holds it.
    """
    with open(os.path.join(FOLDER, f'{name}.lock'), 'w', encoding='utf-8') as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True  # closing the file lets go of the lock


def read_status(name, default):
    """ How the last sync went, whichever process ran it """
    try:
        with open(os.path.join(FOLDER, f'{name}_sync.json'), encoding='utf-8') as file:
            return {**default, **json.load(file)}
    except (OSError, ValueError):
        return dict(default)


def write_status(name, status):
    path = os.path.join(FOLDER, f'{name}_sync.json')
    temporary = f'{path}.{os.getpid()}.{threading.get_ident()}'
    with open(temporary, 'w', encoding='utf-8') as file:
        json.dump(status, file)
    os.replace(temporary, path)  # readers see the old file or the new one, never half of one


def _refresh_forever(jobs):
    with only_one('refresh'):  # waits here for as long as another process is doing it
        due = {sync: 0 for sync, _ in jobs}  # everything once at the start
        while True:
            for sync, seconds in jobs:
                if time.time() < due[sync]:
                    continue
                failed = True
                try:
                    failed = bool(sync().get('error'))
                except Exception:  # whatever goes wrong, the timer keeps going
                    app.logger.exception(f'Background refresh: {sync.__name__} failed')
                due[sync] = time.time() + (min(RETRY_SECONDS, seconds) if failed else seconds)
            time.sleep(max(1, min(due.values()) - time.time()))


def start_refresh(*jobs):
    """ jobs: (sync function, seconds between runs) """
    threading.Thread(target=_refresh_forever, args=(jobs,), daemon=True, name='refresh').start()
