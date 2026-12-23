import threading

from rest_framework.exceptions import Throttled


class Slots:
    """How many requests of one kind a web process works on at once.

    `with SLOTS:` holds one for the block. When all are taken it does not
    wait: the request answers 429 with Retry-After, and the process keeps
    room for everything else. Celery workers do not use them.
    """

    def __init__(self, limit: int, retry_after: int = 5):
        self._free = threading.BoundedSemaphore(limit)
        self._retry_after = retry_after

    def __enter__(self):
        if not self._free.acquire(blocking=False):
            raise Throttled(wait=self._retry_after, detail="The server is busy.")
        return self

    def __exit__(self, *exc):
        self._free.release()


# Apart, so that one kind of slow work never keeps a wallet from another.
# Together they stay below the threads of a web process, which leaves room for
# the requests that need none. Take a slot around the slow call only, after
# the request's body has been read.
#
# Files: mint downloads and media uploads.
TRANSFER_SLOTS = Slots(2, retry_after=10)
# What hands over something signed, and a vault ceremony in progress. Also the
# timestamp, nonce, fee, hash, signature and verify calls that come before
# every ordinary send: one send makes them in turn, so it never holds more than
# one slot, and the node answers each from its own state. Signing in checks a
# signature too.
SEND_SLOTS = Slots(5)
# Answers the node or this service waits for from another machine: Bitcoin
# explorers, arbiters, beacons.
LOOKUP_SLOTS = Slots(2)
# Every other node call: NFT data and the vBTC preparations, which can take the
# node many seconds.
NODE_SLOTS = Slots(3)
