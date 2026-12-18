"""Disposable tables shared by the mixed-wheel integration tests."""

import os
from uuid import uuid4

import boto3
import pytest

from zae_limiter import SyncRepository, __version__, schema


@pytest.fixture(scope="module")
def repo():
    endpoint = os.environ["ZAE_TEST_ENDPOINT"]
    assert endpoint.startswith(("http://127.0.0.1:", "http://localhost:"))
    name = f"rust-{uuid4().hex}"
    ddb = boto3.client("dynamodb", region_name="us-east-1", endpoint_url=endpoint)
    ddb.create_table(**schema.get_table_definition(name))
    try:
        bootstrap = SyncRepository(name, "us-east-1", endpoint, _skip_deprecation_warning=True)
        bootstrap.set_version_record("0.11.0", __version__)
        bootstrap.register_namespace("default")
        bootstrap.register_namespace("tenant")
        bootstrap.close()
        client = SyncRepository.connect(stack=name, region="us-east-1", endpoint_url=endpoint)
        yield client
        client.close()
    finally:
        ddb.delete_table(TableName=name)
