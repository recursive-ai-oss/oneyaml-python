"""A read creates Python objects, and creating one can run other Python code (a finalizer, a
collector callback) on the same thread. That code may use the document."""

import gc
import sys
import threading

import pytest

import oneyaml
from oneyaml import _pure
from oneyaml._pure import _comments

TEXT = "a: !t x\nk: [!v {p: 1}]\n? {q: 1}\n: 2\nlist: [1, 2]\n"

READS = {
    "to_python": lambda doc: doc.to_python(),
    "item": lambda doc: doc["a"],
    "keys": lambda doc: list(doc),
    "pointer": lambda doc: doc.at("/k").to_python(),
    "locate": lambda doc: doc.locate(("list", 0)),
    "info": lambda doc: (doc["list"].position, doc["list"].comment, doc["list"].style),
}


# The test switch of the native backend that runs a collection inside ``info`` and ``locate``,
# which call no Python code of their own.
COLLECT_IN_READ = 6


def _during(api, read, doc, use):
    """Run ``read(doc)``, calling ``use`` from inside whatever Python code and garbage
    collections the read sets off. What ``use`` raises is kept. A read during which ``use``
    never ran would prove nothing, so that fails."""
    ran = []
    failures = []
    busy = []

    def run(*_):
        if not busy:
            busy.append(1)
            ran.append(1)
            try:
                use(doc)
            except Exception as exc:  # noqa: BLE001 - a callback cannot raise usefully
                failures.append(exc)
            finally:
                busy.pop()

    def on_call(frame, event, arg):
        # Only the calls made to build a value. A named tuple (``Location``) is built by a
        # lambda; a free-threaded build may collect nothing during so short a read.
        if event == "call" and frame.f_code.co_name in ("__init__", "<lambda>"):
            run()

    # PyPy has neither collection thresholds nor these callbacks; there the calls alone count.
    collects = hasattr(gc, "get_threshold") and hasattr(gc, "callbacks")
    if collects:
        old = gc.get_threshold()
        gc.callbacks.append(run)
    sys.setprofile(on_call)
    try:
        if api.name == "native":
            api.impl._test_hook(COLLECT_IN_READ)
        if collects:
            gc.set_threshold(1)
        result = read(doc)
    finally:
        sys.setprofile(None)
        if collects:
            gc.set_threshold(*old)
            gc.callbacks.remove(run)
        if api.name == "native":
            api.impl._test_hook(0)
    assert ran, "nothing ran during the read"
    return result, failures


@pytest.mark.parametrize("name", READS)
def test_a_read_from_inside_a_read(api, name):
    doc = oneyaml.parse(TEXT)
    want = READS[name](doc)
    got, failures = _during(api, READS[name], doc, lambda d: d.locate("/list"))
    assert failures == []
    assert got == want


@pytest.mark.parametrize("name", ["to_python", "keys", "locate"])
def test_an_edit_from_inside_a_read(api, name):
    doc = oneyaml.parse(TEXT)
    want = READS[name](doc)

    def edit(d):
        d["added"] = 1

    got, failures = _during(api, READS[name], doc, edit)
    assert failures == []
    assert str(doc) == TEXT + "added: 1\n"
    # A read answers from the document as it was at one moment: before the edit or after it.
    assert got in (want, READS[name](doc))


@pytest.mark.parametrize("call", ["info", "locate"])
def test_a_read_that_another_threads_edit_runs_into_is_made_again(monkeypatch, call):
    """The edit lands between the read taking the text and taking a position in it."""
    handle = _pure.parse("n: 0\n", oneyaml.Limits())
    entry_start = _comments.entry_start
    edits = []

    def edit_first(doc, loc):
        if not edits:
            edits.append(threading.Thread(target=handle.set, args=(0, ["n"], 10**9)))
            edits[0].start()
            edits[0].join()
        return entry_start(doc, loc)

    monkeypatch.setattr(_comments, "entry_start", edit_first)
    got = getattr(handle, call)(0, ["n"])
    assert edits and got == getattr(handle, call)(0, ["n"])


def test_threads_reading_the_handle_while_another_edits(impl):
    """The backend handle on its own, without the lock a ``Document`` holds around it: every read
    sees one whole version of the text."""
    text = "items: [" + ", ".join(f"!t {i}" for i in range(200)) + "]\nn: 0\n"
    handle = impl.parse(text, oneyaml.Limits())
    items = [oneyaml.Tagged("!t", str(i)) for i in range(200)]
    stop = threading.Event()
    failures = []

    def read():
        try:
            while not stop.is_set():
                got = handle.value(0, [])
                assert got["items"] == items and 0 <= got["n"] <= 300
                assert handle.keys(0, []) == ["items", "n"]
                handle.info(0, ["n"])
                assert handle.locate(0, ["n"])[:2] == (2, 4)
        except Exception as exc:  # noqa: BLE001 - reported by the test thread
            failures.append(exc)

    readers = [threading.Thread(target=read) for _ in range(4)]
    for t in readers:
        t.start()
    try:
        for i in range(1, 301):
            handle.set(0, ["n"], i)
    finally:
        stop.set()
        for t in readers:
            t.join()
    assert failures == []
    assert handle.value(0, ["n"]) == 300
