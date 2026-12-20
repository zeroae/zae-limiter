"""Smoke-test the installed wheel with python -I, outside the source import path."""

import sys
from importlib.metadata import version
from importlib.resources import files
from importlib.util import find_spec

import zae_limiter
from zae_limiter_aggregator import handler
from zae_limiter_provisioner import on_event

expected, kind = sys.argv[1:]
assert version("zae-limiter") == zae_limiter.__version__ == expected
assert callable(handler) and callable(on_event)
assert zae_limiter.RateLimiter and zae_limiter.SyncRateLimiter
for template in ("infra/cfn_template.yaml", "loadtest/cfn_template.yaml"):
    assert files("zae_limiter").joinpath(template).is_file(), template

if kind == "native":
    from zae_limiter import _native, native

    assert _native.Engine and _native.Reservation
    assert native.RateLimiter and native.SyncRateLimiter
    print(f"Loaded {expected} from {_native.__file__}")
else:
    assert kind == "pure"
    assert find_spec("zae_limiter._native") is None
    print(f"Loaded pure Python {expected} from {zae_limiter.__file__}")
