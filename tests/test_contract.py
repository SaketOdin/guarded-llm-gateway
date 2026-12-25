"""Contract test: everything the translator emits must validate against the gateway's real request schema.

``app.domain.MessagesRequest`` is the code in ``gateway/`` (``pip install -e ./gateway``), the same code the compose
stack runs, with ``extra="forbid"``. If either side drifts, this fails in CI instead of as a 422
(mapped to 502 ``gateway_contract_error``) in production.
"""

from __future__ import annotations

import pytest
from app.domain import MessagesRequest

from guarded_gateway.validate.contract import check_against_gateway_schema, sample_bodies, translate_sample

BODIES = sample_bodies()


def test_case_count():
    assert len(BODIES) >= 50


@pytest.mark.parametrize("body", BODIES)
def test_translated_request_validates_against_gateway_schema(body):
    MessagesRequest.model_validate(translate_sample(body))  # raises on any field the gateway would reject


def test_check_helper_reports_no_failures():
    n, failures = check_against_gateway_schema()
    assert n == len(BODIES) and failures == []
