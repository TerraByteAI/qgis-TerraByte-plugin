"""Read a batch of tiles on a worker thread and publish the results for the run controller."""
from __future__ import annotations

import copy
import queue
import threading
import time

from .grid import tile_has_imagery, tile_png_steps, tile_rgb_steps

READ_AHEAD = 8


class TileReader(threading.Thread):
    """Reads the tiles of one batch off the interface thread (see the module notes)."""

    def __init__(self, source: str, area, tiles, check: bool = False):
        super().__init__(name="RoadExtractor-tiles", daemon=True)
        self.source, self.area, self.tiles, self.check = source, copy.copy(area), list(tiles), check
        self.out: "queue.Queue" = queue.Queue()
        self.halt = threading.Event()
        self.room = threading.Semaphore(READ_AHEAD)
        self.read_s = 0.0
        self.read_n = 0

    def stop(self) -> None:
        self.halt.set()

    def taken(self) -> None:
        self.room.release()

    def run(self) -> None:
        try:
            for r, c in self.tiles:
                while not self.room.acquire(timeout=0.05):
                    if self.halt.is_set():
                        return
                if self.halt.is_set():
                    return
                t0 = time.perf_counter()
                steps = (tile_rgb_steps if self.check else tile_png_steps)(self.source, self.area, r, c)
                while True:
                    if self.halt.is_set():
                        return
                    try:
                        next(steps)
                    except StopIteration as done:
                        value = done.value
                        break
                self.read_s += time.perf_counter() - t0
                self.read_n += 1
                self.out.put(("tile", r, c, tile_has_imagery(value) if self.check else value))
        except Exception as e:
            self.out.put(("error", None, None, e))
        finally:
            self.out.put(("end", None, None, None))
