"""The debugger of xeus-python: swatter, plus Jupyter's extensions of
the Debug Adapter Protocol (DAP).

Everything runs in process. xeus-python's xdebugger.cpp sends each request
with ``XDebugger.request``, which returns the response. The events
(stopped, continued, output...) are sent by whichever thread produces them,
through the ``send_event`` callback given to XDebugger.

Two kinds of runtime:

* multi-threaded (native, xeus-zmq): requests come from the control thread,
  also while a cell is stopped; xeus queues the events and publishes them on
  IOPub from its own thread.
* single-threaded (WASM, xeus-lite): there is only the thread running the
  cells. While a cell is stopped, that thread waits in the debugger, which
  calls ``recv()`` to get the next control message; xeus-lite handles the
  events synchronously, within ``send_event``.
"""

import itertools
import os
import re
import sys
import threading
from typing import Callable, Optional

import IPython
from IPython.core.getipython import get_ipython

from swatter import Context, DebugError, Debugger, RunOn

# Code that runs the cells: never stopped in, nor shown in stacks; stepping
# out of a cell ends the step.
HIDDEN_PATHS = [
    os.path.dirname(IPython.__file__),
    os.path.dirname(
        os.path.abspath(__file__)
    ),  # xeus_python_shell, this module included
    "<string>",  # code run by the kernel with exec()
]

_HIDDEN_VARIABLES = {
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
    "__annotations__",
    "__builtins__",
    "__builtin__",
    "__display__",
    "get_ipython",
    "exit",
    "quit",
    "In",
    "Out",
    "_oh",
    "_dh",
    "_",
    "__",
    "___",
}


def is_user_variable(name: str) -> bool:
    """False for the kernel's and IPython's own variables."""
    return (
        name not in _HIDDEN_VARIABLES
        and not re.match(r"_\d", name)
        and not name.startswith("_i")
    )


class XDebugger:
    """Created by xeus-python's xdebugger.cpp with the kernel's user namespace.

    ``send_event(event: dict)`` is called with every DAP event, from any
    thread (the control thread, a stopped thread, a thread being traced...),
    while swatter holds its send lock (reentrant).

    * Multi-threaded: it must only hand the event over (xeus' post_event).
    * Single-threaded: it may handle the event right away, including sending
      requests with ``request`` (e.g. ``threads`` on a stopped event).

    ``recv()``: given on single-threaded runtimes only (it makes the debugger
    single-threaded). Called while a cell is stopped, on its thread: blocks
    until the next control message, has xeus process it (xeus calls
    ``request`` for the DAP requests) and returns None. It may also return
    a DAP request (dict) for the debugger to handle; its response then goes
    nowhere.
    """

    def __init__(
        self,
        user_ns: dict,
        send_event: Optional[Callable[[dict], None]] = None,
        recv: Optional[Callable[[], Optional[dict]]] = None,
    ):
        shell = get_ipython()
        # The cells run in IPython's namespace (not in the kernel's globals).
        self.user_ns = shell.user_ns if shell is not None else user_ns
        self.threaded = recv is None
        self.debugger = Debugger(
            self._send, recv, threaded=self.threaded, hidden_paths=HIDDEN_PATHS
        )
        if self.threaded:
            # Created on the control thread, which must never stop. When
            # single-threaded, the only thread runs the cells: it stays
            # tracked (the debugger's own work never stops anyway).
            self.debugger.untrack_thread()
        self.debugger.user_namespace = self.user_ns  # also used without a debug session
        # Jupyter clients expect "initialized" after the attach response, as debugpy sends it.
        self.debugger.initialized_after = "attach"
        self.debugger.capabilities["supportsTerminateRequest"] = (
            False  # never terminate the kernel
        )
        self.debugger.capabilities["supportsModulesRequest"] = True
        self._register_requests()

        self._send_event = send_event
        self._waiting = {}  # seq of a request -> [threading.Event, response]
        self._seqs = itertools.count(-1, -1)  # never collide with the client's

        if shell is not None:
            shell.events.register("pre_run_cell", self._before_cell)

    # ---------------------------------------------------------- transport

    def _send(self, message: dict) -> None:
        if message.get("type") == "response":
            waiter = self._waiting.get(message.get("request_seq"))
            if waiter is not None:
                waiter[1] = message
                waiter[0].set()
            return  # a response nobody waits for any more (timed out)
        if self._send_event is not None:
            self._send_event(message)

    def request(self, message: dict, timeout: float = 30) -> dict:
        """Handle a request and return its response.

        Multi-threaded: called by xdebugger.cpp on the control thread, and on
        xeus' event thread (the threads request sent when a stopped event is
        handled); neither must ever stop. A request about a stopped thread
        runs on that thread: wait for it, at most `timeout` seconds.

        Single-threaded: called on the only thread, stopped or not; every
        request runs before handle() returns, so there is nothing to wait for.
        """
        if self.threaded:
            self.debugger.untrack_thread()
        seq = next(self._seqs)
        waiter = self._waiting[seq] = [threading.Event(), None]
        try:
            self.debugger.handle({**message, "seq": seq})
            if not (waiter[0].wait(timeout) if self.threaded else waiter[0].is_set()):
                raise TimeoutError(f"no response to {message.get('command')}")
            response = waiter[1]
        except Exception as e:
            response = {
                "type": "response",
                "command": message.get("command", ""),
                "success": False,
                "message": f"{type(e).__name__}: {e}",
                "body": {},
            }
        finally:
            del self._waiting[seq]
        response["request_seq"] = message.get("seq", 0)
        return response

    def _before_cell(self, info=None) -> None:
        # References to variables of the namespace (inspectVariables) are
        # valid until the next cell.
        self.debugger.release_references()

    # ----------------------------------------------------------- requests

    def _register_requests(self) -> None:
        debugger = self.debugger
        builtin_initialize = debugger.requests["initialize"][0]
        builtin_variables = debugger.requests["variables"][0]

        def initialize(ctx: Context, args: dict):
            debugger.start(self.user_ns)  # a new debug session
            return builtin_initialize(ctx, args)

        def disconnect(ctx: Context, args: dict):
            debugger.stop()  # even with terminateDebuggee: the kernel keeps running

        def variables(ctx: Context, args: dict):
            body = builtin_variables(ctx, args)
            body["variables"] = [
                v for v in body["variables"] if is_user_variable(v["name"])
            ]
            return body

        debugger.add_request("initialize", initialize)
        debugger.add_request("disconnect", disconnect)
        debugger.add_request("terminate", disconnect)
        debugger.add_request("variables", variables, RunOn.STOPPED_THREAD_IF_ANY)
        debugger.add_request("modules", modules)
        debugger.add_request("inspectVariables", self._inspect_variables)
        debugger.add_request(
            "richInspectVariables", rich_inspect_variables, RunOn.STOPPED_THREAD_IF_ANY
        )
        debugger.add_request(
            "copyToGlobals",
            copy_to_globals,
            RunOn.STOPPED_THREAD,
            designated_by="srcFrameId",
        )

    def _inspect_variables(self, ctx: Context, args: dict):
        """The variables of the user namespace (Jupyter's variable explorer)."""
        return {
            "variables": [
                ctx.describe(name, value, name)
                for name, value in list(self.user_ns.items())
                if is_user_variable(name)
            ]
        }


def rich_inspect_variables(ctx: Context, args: dict):
    """The rich representation (mime bundle) of a variable, in a frame of the
    stopped thread if frameId is given, else in the user namespace."""
    name = args.get("variableName", "")
    if not name.isidentifier():
        if name in ("special variables", "function variables"):
            return {"data": {}, "metadata": {}}
        raise DebugError(f"invalid variable name {name!r}")
    value = ctx.evaluate(name, args.get("frameId"))
    data, metadata = get_ipython().display_formatter.format(value)
    return {"data": data, "metadata": metadata}


def copy_to_globals(ctx: Context, args: dict):
    """Copy a variable of a frame into that frame's globals."""
    src, dst = args.get("srcVariableName", ""), args.get("dstVariableName", "")
    if not (src.isidentifier() and dst.isidentifier()):
        raise DebugError(
            "dstVariableName and srcVariableName must be valid identifiers"
        )
    frame = ctx.frame(args["srcFrameId"])
    value = ctx.evaluate(src, args["srcFrameId"])
    frame.f_globals[dst] = value
    var = ctx.describe(dst, value, dst, frame)
    return {key: var[key] for key in ("value", "type", "variablesReference")}


def modules(ctx: Context, args: dict):
    """The loaded modules that come from a .py file."""
    loaded = list(sys.modules.values())
    start = args.get("startModule", 0)
    count = args.get("moduleCount") or len(loaded)
    result = []
    for index, module in enumerate(loaded[start : start + count], start):
        origin = getattr(getattr(module, "__spec__", None), "origin", None)
        if isinstance(origin, str) and origin.endswith(".py"):
            result.append({"id": index, "name": module.__name__, "path": origin})
    return {"modules": result, "totalModules": len(loaded)}
