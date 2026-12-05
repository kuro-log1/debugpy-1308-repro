# debugpy #1308 reproduction

Reproduction for [microsoft/debugpy#1308](https://github.com/microsoft/debugpy/issues/1308):
after a client connects to a `python -m debugpy --listen` port and closes the
connection right away, as `nc -z` does, the adapter stops accepting clients.
Later clients connect, but never get a response.

## Cause

The adapter accepts client connections on one thread, and `Client.__init__`
writes three events (two telemetry `output` events and `debugpySockets`) on
that thread. If the client has already gone, one of those writes raises
`NoMoreMessages` or `JsonIOError`. Nothing catches it, so the accept thread
ends. The listening socket stays open and the adapter process stays up, so the
OS keeps completing new connections that nobody accepts.

It only happens when the client disconnects before those writes finish, which
on a local machine is within about a millisecond of connecting. In local runs,
closing 1 ms after connecting was already enough to avoid it.

## Running it

Python 3.9 or later, and `psutil`.

```
pip install psutil debugpy
python repro.py                              # the installed debugpy
python repro.py --debugpy-src path/to/debugpy  # a source checkout
```

Each probe kind runs 10 times, each time with a fresh program. A run is "ok"
when two attaches after the probe both get every response. Probe kinds:

| kind | what it does |
|---|---|
| none | no probe |
| close | connect, close at once (like `nc -z`) |
| reset | connect, close with `SO_LINGER` 0 (RST) |
| read | connect, read the first bytes, close |
| wait | connect, wait 200 ms, close |

## Results

The [repro workflow](../../actions/workflows/repro.yml) runs the script on
GitHub-hosted runners (Python 3.12) against `microsoft/debugpy` main and against
the fix branch. Each job's summary has the full table for that run.

In [run 47527416039](https://github.com/kuro-log1/debugpy-1308-repro/actions/runs/47527416039)
(main at 5e66392, fix at e8c1f71; runner images ubuntu-26.04,
windows-2025-vs2026 and macos-26-arm64), each probe kind ran 10 times on each
OS. A run fails when an attach after the probe gets no response. The tables
show how many of those 10 runs failed.

Before (main):

| probe | Linux | Windows | macOS |
|---|---|---|---|
| none | 0 | 0 | 0 |
| close | 10 | 7 | 10 |
| reset | 10 | 4 | 10 |
| read | 10 | 6 | 3 |
| wait | 0 | 0 | 0 |

After (fix branch):

| probe | Linux | Windows | macOS |
|---|---|---|---|
| none | 0 | 0 | 0 |
| close | 0 | 0 | 0 |
| reset | 0 | 0 | 0 |
| read | 0 | 0 | 0 |
| wait | 0 | 0 | 0 |

It is a race, so on Windows only some runs hit it.

## The fix

Branch [`fix-1308-accept-loop`](https://github.com/kuro-log1/debugpy/tree/fix-1308-accept-loop):

- `Client.__init__` and `Client.report_sockets` treat a failed write as the
  client having disconnected. The channel's reader thread already ends the
  session in that case.
- `accept_worker` catches any exception from the connection handler, logs it,
  and closes that connection, so one bad connection cannot stop the loop.
