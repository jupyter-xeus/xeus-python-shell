"""Tests of xeus_python_shell.debugger, driven as xeus drives it.

The ``Xeus`` fixture stands in for xeus-zmq: the test thread plays the
control thread (requests through ``XDebugger.request``), and an event thread
plays xdap_event_manager_zmq: ``send_event`` queues the events, the event
thread does the ``threads`` round trip for stopped events, keeps the set of
stopped threads and "publishes" the events.

The ``XeusLite`` fixture stands in for xeus-lite (single thread): the test
thread runs the cells and sends the requests; ``send_event`` handles the
events right away, and ``recv`` (called while a cell is stopped) runs the
next scripted step, which sends requests, and returns None.
"""

import collections
import queue
import threading
import time

import pytest

from xeus_python_shell.debugger import XDebugger

CELL = """\
def f(x):
    y = x * 2
    return y
r = f(21)
"""


class Xeus:
    def __init__(self):
        self.ns = {}
        self.events = queue.Queue()
        self.published = []
        self.stopped = set()
        self.seq = 0
        self.debugger = XDebugger(self.ns, self.events.put)
        self.event_thread = threading.Thread(target=self._event_loop)
        self.event_thread.start()

    def _event_loop(self):
        # A C++ thread in xeus, which only runs Python inside request()
        # (which untracks it); this one runs Python all along.
        self.debugger.debugger.untrack_thread()
        while (event := self.events.get()) is not None:
            body = event.get("body", {})
            if event["event"] == "stopped":
                if body.get("allThreadsStopped"):
                    reply = self.debugger.request(
                        {
                            "seq": event["seq"] + 1,
                            "type": "request",
                            "command": "threads",
                        }
                    )
                    self.stopped.update(t["id"] for t in reply["body"]["threads"])
                else:
                    self.stopped.add(body["threadId"])
            elif event["event"] == "continued":
                if body.get("allThreadsContinued"):
                    self.stopped.clear()
                else:
                    self.stopped.discard(body["threadId"])
            self.published.append(event)

    def close(self):
        self.events.put(None)
        self.event_thread.join(5)

    def request(self, command, **arguments):
        self.seq += 1
        reply = self.debugger.request(
            {
                "seq": self.seq,
                "type": "request",
                "command": command,
                "arguments": arguments,
            }
        )
        assert reply["success"], reply
        assert reply["request_seq"] == self.seq
        return reply.get("body", {})

    def published_events(self):
        return [event["event"] for event in self.published]

    def wait(self, predicate, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError(f"timeout; published: {self.published_events()}")


@pytest.fixture
def xeus():
    x = Xeus()
    yield x
    x.close()


def test_requests_without_session(xeus):
    xeus.ns["a"] = [1, 2]
    variables = xeus.request("inspectVariables")["variables"]
    assert any(v["name"] == "a" for v in variables)
    assert xeus.request("modules")["modules"]


def test_breakpoint(xeus, tmp_path):
    path = tmp_path / "cell.py"
    path.write_text(CELL)

    xeus.request("initialize", clientID="test", adapterID="python")
    xeus.request("attach")
    xeus.wait(lambda: "initialized" in xeus.published_events())
    xeus.request(
        "setBreakpoints", source={"path": str(path)}, breakpoints=[{"line": 2}]
    )
    xeus.request("configurationDone")

    code = compile(CELL, str(path), "exec")
    shell = threading.Thread(target=exec, args=(code, xeus.ns), name="shell")
    shell.start()
    try:
        xeus.wait(lambda: xeus.stopped)
        thread_id = next(iter(xeus.stopped))

        frames = xeus.request("stackTrace", threadId=thread_id)["stackFrames"]
        assert frames[0]["line"] == 2
        frame_id = frames[0]["id"]
        scopes = xeus.request("scopes", frameId=frame_id)["scopes"]
        variables = xeus.request(
            "variables", variablesReference=scopes[0]["variablesReference"]
        )["variables"]
        assert "x" in [v["name"] for v in variables]
        assert (
            xeus.request("evaluate", expression="x + 1", frameId=frame_id)["result"]
            == "22"
        )

        xeus.request("continue", threadId=thread_id)
        shell.join(5)
        assert not shell.is_alive()
        assert xeus.ns["r"] == 42
        xeus.wait(lambda: not xeus.stopped)
    finally:
        xeus.request("disconnect")
        shell.join(5)

    xeus.wait(lambda: "continued" in xeus.published_events())
    assert xeus.published_events() == ["initialized", "stopped", "continued"]


class XeusLite:
    def __init__(self):
        self.ns = {}
        self.published = []
        self.stopped = set()
        self.seq = 0
        self.steps = collections.deque()  # run by recv(), one per call
        self.debugger = XDebugger(self.ns, self._on_event, self._recv)

    def _on_event(self, event):
        # xdap_event_manager_emscripten: handled synchronously, on the
        # thread that sends the event.
        body = event.get("body", {})
        if event["event"] == "stopped":
            threads = self.request("threads")["threads"]
            self.stopped.update(t["id"] for t in threads)
        elif event["event"] == "continued":
            self.stopped.clear()
        self.published.append(event)

    def _recv(self):
        assert self.steps, "recv() called with no step left"
        self.steps.popleft()()
        return None

    def request(self, command, **arguments):
        self.seq += 1
        reply = self.debugger.request(
            {
                "seq": self.seq,
                "type": "request",
                "command": command,
                "arguments": arguments,
            }
        )
        assert reply["success"], reply
        assert reply["request_seq"] == self.seq
        return reply.get("body", {})

    def published_events(self):
        return [event["event"] for event in self.published]

    def session(self, path, line):
        self.request("initialize", clientID="test", adapterID="python")
        self.request("attach")
        self.request(
            "setBreakpoints", source={"path": str(path)}, breakpoints=[{"line": line}]
        )
        self.request("configurationDone")

    def run_cell(self, path):
        # On this thread, as xeus-lite runs a cell.
        exec(compile(path.read_text(), str(path), "exec"), self.ns)


@pytest.fixture
def xeus_lite():
    return XeusLite()


def test_requests_without_session_single_threaded(xeus_lite):
    xeus_lite.ns["a"] = [1, 2]
    variables = xeus_lite.request("inspectVariables")["variables"]
    assert any(v["name"] == "a" for v in variables)


def test_breakpoint_single_threaded(xeus_lite, tmp_path):
    x = xeus_lite
    path = tmp_path / "cell.py"
    path.write_text(CELL)
    seen = {}

    def inspect():
        thread_id = next(iter(x.stopped))
        frame = x.request("stackTrace", threadId=thread_id)["stackFrames"][0]
        seen["line"] = frame["line"]
        scopes = x.request("scopes", frameId=frame["id"])["scopes"]
        variables = x.request(
            "variables", variablesReference=scopes[0]["variablesReference"]
        )["variables"]
        seen["names"] = [v["name"] for v in variables]
        seen["x+1"] = x.request("evaluate", expression="x + 1", frameId=frame["id"])[
            "result"
        ]

    x.session(path, 2)
    x.steps.extend(
        [inspect, lambda: x.request("continue", threadId=next(iter(x.stopped)))]
    )
    x.run_cell(path)

    assert seen == {"line": 2, "names": ["x"], "x+1": "22"}
    assert x.ns["r"] == 42
    assert not x.steps and not x.stopped
    assert x.published_events() == ["initialized", "stopped", "continued"]
    x.request("disconnect")


def test_disconnect_while_stopped_single_threaded(xeus_lite, tmp_path):
    x = xeus_lite
    path = tmp_path / "cell.py"
    path.write_text(CELL)

    x.session(path, 2)
    x.steps.append(lambda: x.request("disconnect"))
    x.run_cell(path)  # runs to its end
    assert x.ns["r"] == 42
    assert x.published_events() == ["initialized", "stopped", "continued"]

    # A new session stops again.
    x.published.clear()
    x.session(path, 3)
    x.steps.append(lambda: x.request("continue", threadId=next(iter(x.stopped))))
    x.run_cell(path)
    assert not x.steps
    assert x.published_events() == ["initialized", "stopped", "continued"]
    x.request("disconnect")
