# ADR-121: The sync code is generated from the async code

Status: Accepted

`SyncRateLimiter` used to wrap `RateLimiter` and run each call on an `asyncio` event loop. That
failed under gevent and eventlet. They switch between tasks when a task waits for the network, and
an event loop inside one task blocks all the others or does not run at all.

So the async code is the only source, and a script generates the sync code from it. The script,
`scripts/generate_sync.py`, reads the async source as a syntax tree (AST), changes the tree and
writes it out as Python. `await` goes away, and `boto3` takes the place of `aiobotocore`. A call of
`boto3` is an ordinary blocking call, and once gevent has patched the standard library it can run
other tasks while one waits for the answer. Some of the unit tests are generated from the async ones
in the same way.

The generated files are committed, so that a user can read them and a traceback points at real
lines. CI fails when a generated file does not match its source.

## Consequences

- A change to the async source is complete only when the script has run again. A change made by hand
  in a generated file is lost at the next run.
- Some async code has no faithful sync form that the script can write, for example `asyncio.gather`
  with `return_exceptions`. The script then stops with an error that names the line, and the async
  code has to be written in another way.
