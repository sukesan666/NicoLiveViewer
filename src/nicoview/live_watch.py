"""Live-start toast de-duplication for WebPush notifications.

Stream starts are detected from NicoNico WebPush notifications only;
the app never polls program lists to find new broadcasts. Pushes can
arrive more than once for the same program (reconnect replays, TTL
retries), so the UI layer claims each program ID here before toasting.
"""
import threading

CATEGORIES = ('official', 'channels', 'users')
CATEGORY_SETTINGS = {'official': 'live_notify_official',
                     'channels': 'live_notify_channels',
                     'users': 'live_notify_users'}
MAX_KNOWN = 2000


def category_for_program(program):
    """Map a parsed push program to a notification category, or None."""
    if not isinstance(program, dict):
        return None
    category = program.get('category')
    if category in CATEGORIES:
        return category
    return {'official': 'official', 'channel': 'channels',
            'user': 'users'}.get(program.get('provider'))


class LiveStartTracker:
    """Remember program IDs already toasted, in arrival order."""

    def __init__(self):
        self._lock = threading.Lock()
        self._known = {}

    def claim(self, program_id):
        """Return True the first time an ID is seen, False afterwards."""
        ident = str(program_id or '')
        if not ident:
            return False
        with self._lock:
            if ident in self._known:
                return False
            self._known[ident] = None
            while len(self._known) > MAX_KNOWN:
                self._known.pop(next(iter(self._known)))
            return True

    def reset(self):
        with self._lock:
            self._known = {}
