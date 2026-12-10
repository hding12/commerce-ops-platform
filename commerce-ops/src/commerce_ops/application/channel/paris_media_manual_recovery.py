"""Explicit, one-time manual exception for retained uncertain media history."""
import json
from commerce_ops.application.contracts import InvalidStateError


def manual_recovery_reference(previous, *, reason, accept_delayed_effects):
    if (accept_delayed_effects is not True or not isinstance(reason, str)
            or not reason.strip() or len(reason.strip()) > 500):
        raise InvalidStateError('Manual media recovery requires an explicit delayed-effect risk confirmation and reason')
    old = json.loads(previous.payload.payload_bytes)
    earlier = old.get('recovery')
    status = previous.status.value
    history = [(a.kind.value, a.outcome.value) for a in previous.attempts]
    original_unknown = earlier is None and (
        (status == 'unknown' and history == [('send', 'unknown')])
        or (status == 'needs_review'
            and history == [('send', 'unknown'), ('reconcile', 'unknown')]))
    completed_recovery = (
        status == 'succeeded' and isinstance(earlier, dict)
        and earlier.get('kind') in (None, 'preflight_conflict')
        and history == [('send', 'succeeded')])
    if (previous.payload.payload_schema_version != 'paris.derived_media_replace.v1'
            or not (original_unknown or completed_recovery)):
        raise InvalidStateError('Manual media recovery source is not eligible')
    return {'submission_id': previous.submission_id, 'payload_sha256': previous.payload.payload_sha256,
            'kind': 'manual_attested', 'source_status': status,
            'accept_delayed_effects': True, 'reason': reason.strip()}
