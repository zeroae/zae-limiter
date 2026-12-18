"""Rust-backed admission for the mixed wheel. Use an existing DynamoDB repository.

The repository supplies the table, namespace ID, region and endpoint. The Rust
AWS SDK obtains credentials from its own default provider chain.
"""

from __future__ import annotations

import asyncio
import logging
import warnings
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Self, cast

from . import schedule
from .exceptions import (
    LeaseExpiredError,
    RateLimiterUnavailable,
    RateLimitExceeded,
    ResourceDisabled,
    ValidationError,
)
from .lease import Lease as DegradedLease
from .limiter import OnUnavailable
from .models import Availability, Limit, LimitStatus
from .sync_lease import SyncLease as DegradedSyncLease

if TYPE_CHECKING:
    from .repository import Repository
    from .sync_repository import SyncRepository

try:
    from . import _native
except ImportError as exc:
    raise ImportError("zae_limiter.native requires the Maturin wheel") from exc

logger = logging.getLogger(__name__)


def _rollback(reservation: _native.Reservation) -> None:
    """A failed refund must not mask the application error or cancellation."""
    try:
        reservation.finish(True)
    except _native.NativeError as exc:
        # Only the error category is safe to log. Details can contain entity IDs.
        logger.warning("Native lease rollback failed (%s)", exc.args[0])


def _definition(limit: Limit) -> _native.Definition:
    params, param_tz = schedule.encode(limit.schedule)
    reset, tz = schedule.encode_reset(limit.reset_schedule)
    return (
        limit.name,
        limit.capacity,
        limit.refill_amount,
        limit.refill_period_seconds,
        limit.reset_after_seconds,
        reset or None,
        tz or param_tz or "UTC",
        limit.soft,
        params or None,
    )


def _status(detail: _native.Detail) -> LimitStatus:
    entity, resource, definition, available, requested, exceeded, retry, end, _, _ = detail
    name, capacity, amount, seconds, after, reset, tz, soft, params = definition
    limit = Limit(
        name,
        capacity,
        amount,
        seconds,
        schedule=schedule.decode(params, tz) if params else (),
        reset_schedule=schedule.decode_reset(reset, tz) if reset else (),
        reset_after=timedelta(seconds=after) if after else None,
        soft=soft,
    )
    return LimitStatus(
        entity,
        resource,
        name,
        limit,
        available,
        requested,
        exceeded,
        retry / 1000 if retry is not None else float("inf"),
        end,
    )


@contextmanager
def _errors(entity: str) -> Iterator[None]:
    try:
        yield
    except _native.NativeError as exc:
        kind, value = exc.args
        if kind == "exceeded":
            raise RateLimitExceeded([_status(d) for d in value]) from exc
        if kind == "admission_contended":
            raise RateLimitExceeded([_status(d) for d in value], contended=True) from exc
        if kind == "invalid":
            raise ValidationError("request", entity, value) from exc
        if kind == "expired":
            raise LeaseExpiredError() from exc
        if kind == "disabled":
            raise ResourceDisabled(entity, value, "bucket") from exc
        raise RateLimiterUnavailable(value, entity_id=entity) from exc
    except OverflowError as exc:
        raise ValidationError("amount", entity, str(exc)) from exc


@dataclass(frozen=True)
class LeaseEntry:
    entity_id: str
    resource: str
    limit: Limit
    _shard_id: int


class _View:
    degraded = False

    def __init__(
        self,
        reservation: _native.Reservation,
        entity: str,
        resources: tuple[str, ...],
        resource: str,
    ) -> None:
        self._reservation = reservation
        self._entity = entity
        self.resources = resources
        self._resource = resource

    def resource(self, name: str) -> Self:
        if name not in self.resources:
            raise KeyError(name)
        return type(self)(self._reservation, self._entity, self.resources, name)

    @property
    def entries(self) -> list[LeaseEntry]:
        return [
            LeaseEntry(d[0], d[1], _status(d).limit, d[9])
            for d in self._reservation.details()
            if d[1] == self._resource
        ]

    @property
    def consumed(self) -> dict[str, int]:
        with _errors(self._entity):
            return self._reservation.consumed(self._resource)

    @property
    def bypassed(self) -> bool:
        with _errors(self._entity):
            return any(
                d[8]
                for d in self._reservation.details()
                if d[0] == self._entity and d[1] == self._resource
            )

    @property
    def overdrawn(self) -> list[str]:
        with _errors(self._entity):
            return sorted(
                {
                    d[2][0]
                    for d in self._reservation.details()
                    if d[1] == self._resource and d[2][7] and d[3] < d[4] and not d[8]
                }
            )

    def _declared(self, amounts: dict[str, int]) -> dict[str, int]:
        # Keep the Python pre-1.0 lease contract. The Rust API rejects
        # undeclared limits, so only declared amounts cross the boundary.
        unknown = amounts.keys() - self.consumed.keys()
        if unknown:
            warnings.warn(
                f"Limit(s) {sorted(unknown)} were not declared in acquire(). "
                "Undeclared keys are ignored. Declare a zero estimate to adjust later.",
                FutureWarning,
                stacklevel=3,
            )
            return {k: v for k, v in amounts.items() if k not in unknown}
        return amounts

    def _consume(self, amounts: dict[str, int]) -> None:
        with _errors(self._entity):
            self._reservation.consume(self._resource, amounts)

    def _commit(self) -> None:
        with _errors(self._entity):
            self._reservation.finish(False)


class SyncLease(_View):
    def consume(self, **amounts: int) -> None:
        self._consume(self._declared(amounts))

    def adjust(self, **amounts: int) -> None:
        with _errors(self._entity):
            self._reservation.adjust(self._resource, self._declared(amounts))

    def release(self, **amounts: int) -> None:
        with _errors(self._entity):
            self._reservation.release(self._resource, self._declared(amounts))


class Lease(_View):
    async def consume(self, **amounts: int) -> None:
        # A cancelled waiter must let the in-flight debit join the rollback.
        task = asyncio.create_task(asyncio.to_thread(self._consume, self._declared(amounts)))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def adjust(self, **amounts: int) -> None:
        with _errors(self._entity):
            self._reservation.adjust(self._resource, self._declared(amounts))

    async def release(self, **amounts: int) -> None:
        with _errors(self._entity):
            self._reservation.release(self._resource, self._declared(amounts))


class _Context:
    def __init__(self, repository: Repository | SyncRepository) -> None:
        self.repository = repository

    def _now_ms(self) -> int:
        return self.repository._now_ms()

    def select_shard(
        self,
        entity: str,
        resource: str,
        count: int,
        generation: int,
        owner: tuple[bool, str | None],
    ) -> int:
        repo = self.repository
        repo._learn_shard_count(
            entity,
            resource,
            count,
            meta=owner if (repo.namespace_id, entity) not in repo._entity_cache else None,
            sgen=generation,
        )
        return repo.select_shard(entity, resource, shard_count=count)[0]

    def wcu_hot(self, entity: str, resource: str, shard: int, tc: int) -> bool:
        repo = self.repository
        return repo._fill_images.is_wcu_hot((repo.namespace_id, entity, resource, shard), tc)


class _Client:
    def __init__(
        self, repository: Repository | SyncRepository, *, speculative_writes: bool = True
    ) -> None:
        self.repository = repository
        self._speculative_writes = speculative_writes

    @cached_property
    def _engine(self) -> _native.Engine:
        repo = self.repository
        return _native.Engine(
            repo.table_name,
            repo.namespace_id,
            repo.region,
            repo.endpoint_url,
            _Context(repo),
            self._speculative_writes,
        )

    def _start(
        self,
        entity: str,
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None,
        also: dict[str, dict[str, int]] | None,
    ) -> _native.Reservation:
        if also and (resource in also or limits is not None):
            raise ValidationError("also", resource, "duplicate resource or explicit limits")
        definitions = [_definition(limit) for limit in limits] if limits is not None else None
        parts: list[_native.Part] = [(resource, consume, definitions)]
        parts.extend((name, amounts, None) for name, amounts in (also or {}).items())
        with _errors(entity):
            return self._engine.acquire(entity, parts)

    def _check(
        self, entity: str, resource: str, needed: dict[str, int] | None, limits: list[Limit] | None
    ) -> Availability:
        definitions = [_definition(limit) for limit in limits] if limits is not None else None
        with _errors(entity):
            now = self.repository._now_ms()
            details = self._engine.check(entity, (resource, needed or {}, definitions))
            own = [d for d in details if d[0] == entity]
            return Availability(
                entity, resource, now, [_status(d) for d in own], any(d[8] for d in own)
            )

    def _raise_shards(self, entity_id: str, resource: str) -> int:
        with _errors(entity_id):
            return self._engine.raise_shards(entity_id, resource)

    def _collapse_shards(self, entity_id: str, resource: str) -> int:
        with _errors(entity_id):
            return self._engine.collapse_shards(entity_id, resource)[1]


class SyncRateLimiter(_Client):
    raise_shards = _Client._raise_shards
    collapse_shards = _Client._collapse_shards

    @contextmanager
    def acquire(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None = None,
        on_unavailable: OnUnavailable | None = None,
        *,
        also: dict[str, dict[str, int]] | None = None,
    ) -> Iterator[SyncLease | DegradedSyncLease]:
        try:
            reservation = self._start(entity_id, resource, consume, limits, also)
        except RateLimiterUnavailable:
            if on_unavailable is not OnUnavailable.ALLOW:
                raise
            yield DegradedSyncLease(
                repository=cast("SyncRepository", self.repository), degraded=True
            )
            return
        lease = SyncLease(reservation, entity_id, (resource, *(also or {})), resource)
        try:
            yield lease
        except BaseException:
            _rollback(reservation)
            raise
        else:
            lease._commit()

    def check_availability(
        self,
        entity_id: str,
        resource: str,
        needed: dict[str, int] | None = None,
        limits: list[Limit] | None = None,
    ) -> Availability:
        return self._check(entity_id, resource, needed, limits)


class RateLimiter(_Client):
    async def raise_shards(self, entity_id: str, resource: str) -> int:
        return await asyncio.to_thread(self._raise_shards, entity_id, resource)

    async def collapse_shards(self, entity_id: str, resource: str) -> int:
        return await asyncio.to_thread(self._collapse_shards, entity_id, resource)

    @asynccontextmanager
    async def acquire(
        self,
        entity_id: str,
        resource: str,
        consume: dict[str, int],
        limits: list[Limit] | None = None,
        on_unavailable: OnUnavailable | None = None,
        *,
        also: dict[str, dict[str, int]] | None = None,
    ) -> AsyncIterator[Lease | DegradedLease]:
        task = asyncio.create_task(
            asyncio.to_thread(self._start, entity_id, resource, consume, limits, also)
        )
        try:
            reservation = await asyncio.shield(task)
        except RateLimiterUnavailable:
            if on_unavailable is not OnUnavailable.ALLOW:
                raise
            yield DegradedLease(repository=cast("Repository", self.repository), degraded=True)
            return
        except asyncio.CancelledError:
            # Cancellation cannot stop the AWS request running in a worker.
            reservation = await task
            await asyncio.shield(asyncio.to_thread(_rollback, reservation))
            raise
        lease = Lease(reservation, entity_id, (resource, *(also or {})), resource)
        try:
            yield lease
        except BaseException:
            await asyncio.shield(asyncio.to_thread(_rollback, reservation))
            raise
        else:
            await asyncio.shield(asyncio.to_thread(lease._commit))

    async def check_availability(
        self,
        entity_id: str,
        resource: str,
        needed: dict[str, int] | None = None,
        limits: list[Limit] | None = None,
    ) -> Availability:
        return await asyncio.to_thread(self._check, entity_id, resource, needed, limits)
