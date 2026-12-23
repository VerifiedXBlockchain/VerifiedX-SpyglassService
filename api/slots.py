import threading

from rest_framework.exceptions import Throttled


class Slots:
    """How many requests of one kind a web process works on at once.

    `with SLOTS:` holds one for the block. When all are taken, up to `queue`
    requests wait `wait` seconds for one. The rest, and those that get none,
    answer 429 with Retry-After, and the process keeps room for everything
    else. Celery workers do not use them.
    """

    def __init__(self, limit: int, retry_after: int = 5, queue: int = 0, wait: float = 0):
        self._free = threading.BoundedSemaphore(limit)
        self._room = threading.BoundedSemaphore(limit + queue)
        self._wait = wait
        self._retry_after = retry_after

    def __enter__(self):
        if self._room.acquire(blocking=False):
            if self._free.acquire(timeout=self._wait):
                return self
            self._room.release()
        raise Throttled(wait=self._retry_after, detail="The server is busy.")

    def __exit__(self, *exc):
        self._free.release()
        self._room.release()


# Apart, so that one kind of slow work never keeps a wallet from another.
# Together, with those that may wait, they stay below the threads of a web
# process, which leaves room for the requests that need none. Take a slot around the slow call only, after
# the request's body has been read.
#
# Files: mint downloads and media uploads.
TRANSFER_SLOTS = Slots(2, retry_after=10)
# What hands over something signed, and a vault ceremony in progress. Also the
# timestamp, nonce, fee, hash, signature and verify calls that come before
# every ordinary send: one send makes them in turn, so it never holds more than
# one slot, and the node answers each from its own state. Signing in checks a
# signature too. Wallets that send at the same moment wait their turn.
SEND_SLOTS = Slots(5, queue=10, wait=3)
# Answers the node or this service waits for from another machine: Bitcoin
# explorers, arbiters, beacons.
LOOKUP_SLOTS = Slots(2)
# Every other node call: NFT data and the vBTC preparations, which can take the
# node many seconds.
NODE_SLOTS = Slots(3)
