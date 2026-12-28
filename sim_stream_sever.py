#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic sever simulation for events/stream re-attach semantics.

Reproduces, on demand and against the bridge's real EventStreams code, the
production failure of 2026-12-28: the Railway edge caps an HTTP request at
900s and cuts the consumer's stream mid-body; the bridge keeps draining the
inbox into the dead connection (advancing the saved watch position past
messages the consumer never received), and the consumer's re-attach on the
same inbox stalls behind the still-registered dead listener.

The sever is modelled exactly the way the edge cut behaved from the
bridge's point of view: after the sever, the bridge's sends keep
"succeeding" (the bridge<->edge leg accepts the bytes) while the consumer
receives nothing (the client<->edge leg is gone).

Timeline (scripted, no wall-clock races; every step waits on a state
predicate):
  1. Consumer attaches (connection A) to a named inbox with one watch.
  2. Speaker posts messages 1-3; consumer receives them; consumer's
     confirmed cursor = 3.
  3. SEVER: the link goes down (sends are swallowed, consumer gets none).
  4. Speaker posts messages 4-6; the bridge drains them into the void and
     the saved watch position advances past them.
  5. The consumer retries attaching (connection B) on the SAME inbox.
     - production mode (anonymous attach, no cursor; run on main):
       B stalls with "This inbox already has a listener". The harness
       then reaps A (cancels it, as the bridge eventually does) and B
       attaches -- but 4-6 are behind the saved position and are never
       delivered. They are LOST.
     - fixed mode (consumer+epoch attach with resume cursor; run on the
       staging branch): B supersedes A immediately and the cursor rewind
       replays 4-6 exactly once.
  6. Speaker posts message 7; the consumer receives it exactly once.

Usage:
  python3 sim_stream_sever.py --expect production   # on main
  python3 sim_stream_sever.py --expect fixed        # on staging-events-robustness
Exit status is 0 when the observed behaviour matches the expectation.
"""

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from event_streams import EventStreams  # noqa: E402
from mcp_events import EVENT_NAME, EventError, EventManager  # noqa: E402
from test_mcp_events import CHANNEL, Backend, Sender  # noqa: E402

OWNER = "owner"
INBOX = "simbox"
WATCH_ID = "codex-messages"
WATCH = {"channel_id": CHANNEL, "trigger": "message"}
CONSUMER = "sim-consumer"
HISTORY_EPOCH = "epoch1"


async def wait_until(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return pred()


class Link:
    """One connection's delivery path. The sever kills connection A's
    client<->edge leg: the bridge's sends on A keep "succeeding" (the
    bridge<->edge leg accepts the bytes) while the consumer receives
    nothing. A re-attach is a NEW connection with its own, healthy link.
    """

    def __init__(self, consumer):
        self.consumer = consumer
        self.up = True

    async def send(self, phase, params):
        if phase != "event":
            return
        seq = int(params["data"]["message_id"].split(":")[1])
        (self.consumer.received if self.up else self.consumer.voided).append(seq)


class Consumer:
    """The logical consumer (the Codex app-server). Tracks what it
    actually received across all of its connections, and what the bridge
    sent into the dead leg after the sever."""

    def __init__(self):
        self.received = []
        self.voided = []


class Sim:
    def __init__(self, mode):
        self.mode = mode
        self.directory = tempfile.TemporaryDirectory()
        self.path = str(Path(self.directory.name) / "events.sqlite")
        self.backend = Backend()
        self.manager = EventManager(
            self.path, self.backend, {"owner"}.__contains__, sender=Sender()
        )
        self.streams = EventStreams(self.manager, managed=True)
        self.consumer = Consumer()
        self.tasks = []
        self.stalled = None

    def saved_position(self):
        row = self.manager.db.execute(
            "SELECT position FROM stream_watches WHERE owner=? AND inbox=? AND id=?",
            (OWNER, INBOX, WATCH_ID),
        ).fetchone()
        return row[0] if row else None

    def post(self, *seqs):
        for seq in seqs:
            self.backend.message(seq, message=f"SIM-MSG-{seq}")
        self.streams.notify(CHANNEL)

    async def attach(self, **kwargs):
        link = Link(self.consumer)
        task = asyncio.create_task(
            self.streams.stream(OWNER, EVENT_NAME, kwargs["arguments"], link.send,
                                **({"cursor": kwargs["cursor"]} if "cursor" in kwargs else {}))
        )
        self.tasks.append(task)
        return task, link

    async def run(self):
        await self.streams.put(OWNER, INBOX, WATCH_ID, WATCH)
        fixed = self.mode == "fixed"
        # 1-2. Attach A; speaker posts 1-3; consumer receives them.
        args_a = {"inbox": INBOX}
        if fixed:
            args_a.update({"consumer": CONSUMER, "epoch": 1})
        task_a, link_a = await self.attach(arguments=args_a)
        assert await wait_until(lambda: len(self.streams.listeners) == 1), "A never attached"
        self.post(1, 2, 3)
        assert await wait_until(lambda: self.consumer.received == [1, 2, 3]), (
            f"warm-up delivery wrong: {self.consumer.received}"
        )
        # 3. SEVER connection A mid-flow (the edge cut).
        link_a.up = False
        # 4. Speaker posts 4-6 during the outage; bridge drains them into
        #    the void and advances the saved watch position past them.
        self.post(4, 5, 6)
        assert await wait_until(lambda: (self.saved_position() or 0) >= 6), (
            f"bridge never drained outage messages; position={self.saved_position()}"
        )
        assert self.consumer.voided == [4, 5, 6], f"void model wrong: {self.consumer.voided}"
        # 5. Consumer retries on the SAME inbox (connection B).
        if fixed:
            cursor = json.dumps(
                {"channels": {CHANNEL: {"epoch": HISTORY_EPOCH, "seq": 3}}}
            )
            task_b, _link_b = await self.attach(
                arguments={"inbox": INBOX, "consumer": CONSUMER, "epoch": 2},
                cursor=cursor,
            )
            self.stalled = False
            # Superseded A terminates on its own.
            assert await wait_until(lambda: task_a.done()), "superseded A never terminated"
        else:
            try:
                await self.streams.stream(
                    OWNER, EVENT_NAME, {"inbox": INBOX}, Link(self.consumer).send
                )
                self.stalled = False
            except EventError as error:
                self.stalled = "already has a listener" in error.message
            assert self.stalled, "production re-attach did not stall as expected"
            # The bridge eventually reaps the corpse; only then can B in.
            task_a.cancel()
            await asyncio.gather(task_a, return_exceptions=True)
            assert await wait_until(lambda: len(self.streams.listeners) == 0)
            task_b, _link_b = await self.attach(arguments={"inbox": INBOX})
            assert await wait_until(lambda: len(self.streams.listeners) == 1)
        # 6. Speaker posts 7; consumer receives it exactly once. In fixed
        #    mode the replay of 4-6 must land first (or with it).
        self.post(7)
        expected_tail = [4, 5, 6, 7] if fixed else [7]
        assert await wait_until(
            lambda: self.consumer.received[3:] == expected_tail
        ), f"post-reattach delivery wrong: {self.consumer.received}"
        # Settle: one more reconciliation pass must not duplicate anything.
        self.streams.notify(CHANNEL)
        await asyncio.sleep(0.3)
        return task_b

    async def cleanup(self):
        self.streams.close()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.manager.close()
        self.directory.cleanup()

    def report(self):
        rows = []
        for seq in range(1, 8):
            count = self.consumer.received.count(seq)
            rows.append((seq, count >= 1, count > 1, seq in self.consumer.voided and count == 0))
        print(f"mode={self.mode}  re-attach stalled behind dead listener: {self.stalled}")
        print("msg | posted | delivered | duplicated | lost (sent into dead leg, never received)")
        for seq, delivered, dup, lost in rows:
            print(f" {seq}  |  yes   |   {'yes' if delivered else 'NO '}     |    {'yes' if dup else 'no'}     | {'YES' if lost else 'no'}")
        lost = {seq for seq, d, _, _ in rows if not d}
        dups = {seq for seq, _, dp, _ in rows if dp}
        if self.mode == "production":
            ok = self.stalled and lost == {4, 5, 6} and not dups
            verdict = "PRODUCTION SIGNATURE REPRODUCED" if ok else "MISMATCH vs production signature"
        else:
            ok = not self.stalled and not lost and not dups
            verdict = "FIXED BEHAVIOUR CONFIRMED" if ok else "MISMATCH vs fixed behaviour"
        print(f"lost={sorted(lost)} duplicated={sorted(dups)}  ->  {verdict}")
        return ok


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect", choices=["production", "fixed"], required=True)
    args = parser.parse_args()
    sim = Sim(args.expect)
    try:
        await sim.run()
        ok = sim.report()
    finally:
        await sim.cleanup()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
