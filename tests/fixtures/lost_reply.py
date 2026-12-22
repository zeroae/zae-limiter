"""Replace a DynamoDB reply below the SDK's retry loop (#731).

moto answers inside ``endpoint._send``'s caller, so a reply cannot be lost at
the socket. :class:`ReplyFaults` wraps ``endpoint._do_get_response`` instead:
the one call botocore and aiobotocore make per send, inside the loop that
decides whether to send again. A fault lets the request reach moto (the write
lands) and then hands the SDK a timeout or an error reply in its place, which
is what a client sees when the reply is lost on the way back.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from botocore.awsrequest import AWSResponse
from botocore.compat import HTTPHeaders
from botocore.exceptions import ReadTimeoutError


def _any(_body: dict[str, Any]) -> bool:
    return True


def _response(request: Any, status: int) -> AWSResponse:
    """An already-read, empty-bodied reply, as moto's own replies are."""
    http = AWSResponse(request.url, status, HTTPHeaders(), None)
    vars(http)["_content"] = b"{}"  # the attribute is not in botocore's stubs
    return http


@dataclass
class _Fault:
    operation: str
    match: Callable[[dict[str, Any]], bool]
    land: bool
    status: int | None
    code: str
    remaining: int


class ReplyFaults:
    """Record every send of a client and replace chosen replies.

    Works on an aiobotocore client and on a boto3 one. ``sends`` lists every
    request that reached the endpoint as ``(operation, body)``, re-sends
    included, so a test can count how often a write was sent.
    """

    def __init__(self, client: Any, *, idempotent_transactions: bool = False) -> None:
        self.sends: list[tuple[str, dict[str, Any]]] = []
        self._faults: list[_Fault] = []
        self._endpoint = client._endpoint
        self._real = self._endpoint._do_get_response
        # moto ignores ClientRequestToken; DynamoDB answers a repeated token
        # with success and applies nothing. Emulated only on request.
        self._idempotent = idempotent_transactions
        self._landed_tokens: set[str] = set()
        if inspect.iscoroutinefunction(self._real):
            self._endpoint._do_get_response = self._async_send
        else:
            self._endpoint._do_get_response = self._sync_send

    def restore(self) -> None:
        self._endpoint._do_get_response = self._real

    def lose(
        self,
        operation: str,
        *,
        status: int | None = None,
        code: str = "InternalServerError",
        land: bool = True,
        times: int = 1,
        match: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        """Replace the reply of the next ``times`` matching sends.

        Args:
            operation: The API name, e.g. ``"UpdateItem"``.
            status: None loses the reply (a read timeout); a number answers
                with that HTTP status and ``code`` instead.
            code: The error code of an answered fault.
            land: Whether the request reaches DynamoDB before its reply is
                replaced. False models a refusal that wrote nothing.
            times: How many matching sends to fault.
            match: Narrows the fault to requests whose JSON body it accepts.
        """
        self._faults.append(_Fault(operation, match or _any, land, status, code, times))

    def count(self, operation: str, match: Callable[[dict[str, Any]], bool] | None = None) -> int:
        return sum(
            1 for name, body in self.sends if name == operation and (match is None or match(body))
        )

    def tokens(self, match: Callable[[dict[str, Any]], bool] | None = None) -> list[str | None]:
        """The ClientRequestToken of every TransactWriteItems sent, in order."""
        return [
            body.get("ClientRequestToken")
            for name, body in self.sends
            if name == "TransactWriteItems" and (match is None or match(body))
        ]

    def _record(self, request: Any, operation_model: Any) -> tuple[dict[str, Any], _Fault | None]:
        body = json.loads(request.body)
        self.sends.append((operation_model.name, body))
        for fault in self._faults:
            if fault.remaining and fault.operation == operation_model.name and fault.match(body):
                fault.remaining -= 1
                return body, fault
        return body, None

    def _repeated(self, operation_model: Any, body: dict[str, Any]) -> bool:
        return (
            self._idempotent
            and operation_model.name == "TransactWriteItems"
            and body.get("ClientRequestToken") in self._landed_tokens
        )

    def _note_landed(self, operation_model: Any, body: dict[str, Any], result: Any) -> None:
        if operation_model.name != "TransactWriteItems":
            return
        success = result[0]
        if success is not None and success[0].status_code < 300 and "ClientRequestToken" in body:
            self._landed_tokens.add(body["ClientRequestToken"])

    @staticmethod
    def _reply(request: Any, status: int, code: str) -> tuple[Any, None]:
        http = _response(request, status)
        parsed = {
            "Error": {"Code": code, "Message": f"injected {code}"},
            "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": {}},
        }
        return (http, parsed), None

    def _faulted(self, request: Any, fault: _Fault) -> tuple[Any, Any]:
        if fault.status is None:
            return None, ReadTimeoutError(endpoint_url=request.url)
        return self._reply(request, fault.status, fault.code)

    @staticmethod
    def _ok(request: Any) -> tuple[Any, None]:
        http = _response(request, 200)
        return (http, {"ResponseMetadata": {"HTTPStatusCode": 200, "HTTPHeaders": {}}}), None

    async def _async_send(self, request: Any, operation_model: Any, context: Any) -> Any:
        body, fault = self._record(request, operation_model)
        if self._repeated(operation_model, body):
            return self._ok(request)
        if fault is None or fault.land:
            result = await self._real(request, operation_model, context)
            self._note_landed(operation_model, body, result)
            if fault is None:
                return result
        return self._faulted(request, fault)

    def _sync_send(self, request: Any, operation_model: Any, context: Any) -> Any:
        body, fault = self._record(request, operation_model)
        if self._repeated(operation_model, body):
            return self._ok(request)
        if fault is None or fault.land:
            result = self._real(request, operation_model, context)
            self._note_landed(operation_model, body, result)
            if fault is None:
                return result
        return self._faulted(request, fault)
