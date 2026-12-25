"""One request at a time, slower after each "too many requests"."""

import logging
import socket
import time
import urllib.error

log = logging.getLogger(__name__)


class SlowDown(Exception):
    """A site keeps answering "too many requests"."""


class Pace:
    """The rhythm of the requests to one site, or to several sites that share servers."""

    def __init__(self, base: float = 5.0, slowest: float = 12.0, waits: tuple = (30, 60), name: str = "") -> None:
        self.name = name
        self.base, self.slowest = base, slowest     # seconds between two requests
        self.waits = waits                          # after a refusal; then the site is given up for now
        self.gap, self._next = base, 0.0
        self.refused_in_a_row = 0                   # sites given up one after the other
        self.refusals = 0                           # every "too many requests" of this run
        self.closed = False                         # no more requests: the run goes on without this site

    def call(self, fn, *args, **kw):
        waits, silent = [*self.waits, None], 0
        while True:
            left = self._next - time.time()
            if left > 0 and not self.closed:
                time.sleep(left)
            if self.closed:
                raise SlowDown("no more requests in this run")
            self._next = time.time() + self.gap
            try:
                out = fn(*args, **kw)
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
                self.refusals += 1
                wait = waits.pop(0)
                asked = str((e.headers or {}).get("Retry-After") or "")
                asked = int(asked) if asked.isdigit() else 0
                self.gap = min(self.gap * 1.5, self.slowest)
                if wait is None or asked > 300:
                    self.refused_in_a_row += 1
                    raise SlowDown("too many requests") from e
                wait = max(asked, wait)
                log.info("%sToo many requests: waiting %d s, then one request every %.1f s",
                         f"{self.name}: " if self.name else "", wait, self.gap)
                self._next = time.time() + wait
            except (TimeoutError, ConnectionError, urllib.error.URLError) as e:
                silent += 1
                if silent > 2 or isinstance(getattr(e, "reason", None), socket.gaierror):
                    raise                           # three times no answer, or no such address
                self._next = time.time() + 10
            else:
                self.refused_in_a_row = 0
                self.gap = max(self.gap * 0.97, self.base)
                return out

    @property
    def blocked(self) -> bool:
        """Two sites in a row refused: it is the connection that is limited, not one site."""
        return self.refused_in_a_row >= 2
