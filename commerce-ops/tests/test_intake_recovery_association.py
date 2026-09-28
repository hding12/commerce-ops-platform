from dataclasses import replace

import pytest
from commerce_ops.application.intake import review
from commerce_ops.application.intake.codec import encode_session, decode_session
from commerce_ops.application.contracts.errors import InvalidArgumentError
from test_intake_generic_adapter import _session, _proposal, _SUMMARY, T1
from datetime import timedelta


def child():
    return replace(_session(_proposal()), recovery_of_session_id='failed-source',
                   recovery_of_mutation_id='failed-mutation', recovery_of_apply_plan_sha256='a' * 64)


def test_association_survives_edit_regeneration_cancel_and_abandon():
    original = child()
    edited = review.edit_product_name(original, name_es='Nombre nuevo', at=T1)
    running = review.start_ai_run(edited, run_id='another-run', profile_summary=_SUMMARY, at=T1)
    cancelled = review.cancel_ai_run(running, run_id='another-run', at=T1 + timedelta(seconds=1))
    abandoned = review.abandon_session(cancelled, at=T1 + timedelta(seconds=2))
    for session in (original, edited, running, cancelled, abandoned):
        assert session.recovery_of_session_id == 'failed-source'
        assert decode_session(encode_session(session)) == session


def test_old_document_roundtrip_is_unchanged_and_partial_link_rejected():
    old = _session(_proposal())
    document = encode_session(old)
    assert b'recovery_of' not in document
    assert encode_session(decode_session(document)) == document
    with pytest.raises(InvalidArgumentError):
        replace(old, recovery_of_session_id='failed-source')
