from __future__ import annotations

from types import SimpleNamespace

from test_channel_api import make_harness


BASE = "/api/v1/channel/submissions/sub-succeeded"
HASH = "a" * 64


def _install_description_commands(harness):
    calls = []

    def preview(ctx, *, publish_submission_id):
        calls.append(("preview", ctx.actor, publish_submission_id))
        return SimpleNamespace(to_public=lambda: {
            "publish_submission_id": publish_submission_id,
            "plan_id": "pln-conf",
            "channel_account_key": "ml-cuenta-01",
            "listing_key": "LST-0001",
            "external_listing_id": "ML-EXT-1",
            "plain_text": "Descripción aprobada",
            "description_sha256": HASH,
            "sequence": 2,
        })

    def backfill(ctx, *, publish_submission_id, expected_description_sha256):
        calls.append(("backfill", ctx.actor, publish_submission_id, expected_description_sha256))
        return SimpleNamespace(
            submission=harness.store.submissions["sub-succeeded"],
            job=harness.store.jobs["job-succeeded"],
        )

    harness.commands.preview_description_backfill = preview
    harness.commands.backfill_description = backfill
    return calls


def test_description_preview_uses_application_and_returns_public_preview_only():
    harness = make_harness()
    calls = _install_description_commands(harness)

    response = harness.client("alice").get(f"{BASE}/description-preview")

    assert response.status_code == 200
    assert response.json()["data"]["plain_text"] == "Descripción aprobada"
    assert response.json()["data"]["description_sha256"] == HASH
    assert "actor" not in str(response.json())
    assert calls == [("preview", "alice", "sub-succeeded")]


def test_description_backfill_requires_publisher_csrf_and_idempotency():
    harness = make_harness()
    calls = _install_description_commands(harness)
    client = harness.client()
    url = f"{BASE}/description-backfill"
    payload = {"expected_description_sha256": HASH}

    denied = client.post(url, headers={"X-Authenticated-User": "alice"}, json=payload)
    assert denied.status_code == 403
    assert calls == []

    no_csrf = client.post(
        url,
        headers={"X-Authenticated-User": "peter", "Origin": "http://testserver",
                 "Idempotency-Key": "description-recovery-1"},
        json=payload,
    )
    assert no_csrf.status_code == 403
    assert calls == []

    no_idempotency = client.post(
        url,
        headers={"X-Authenticated-User": "peter", "Origin": "http://testserver",
                 "X-CSRF-Token": harness.csrf("peter")},
        json=payload,
    )
    assert no_idempotency.status_code == 400
    assert calls == []

    success = client.post(
        url,
        headers={"X-Authenticated-User": "peter", **harness.write_headers(
            "peter", idem="description-recovery-1",
        )},
        json=payload,
    )
    assert success.status_code == 200
    data = success.json()["data"]
    assert data["submission"]["submission_id"] == "sub-succeeded"
    assert data["job"]["job_id"] == "job-succeeded"
    assert "plain_text" not in str(data)
    assert calls == [("backfill", "peter", "sub-succeeded", HASH)]


def test_description_backfill_rejects_extra_or_invalid_hash_before_application():
    harness = make_harness()
    calls = _install_description_commands(harness)
    client = harness.client()
    headers = {"X-Authenticated-User": "peter", **harness.write_headers(
        "peter", idem="description-recovery-invalid",
    )}

    for payload in (
        {"expected_description_sha256": "bad"},
        {"expected_description_sha256": HASH, "description": "forbidden"},
    ):
        response = client.post(f"{BASE}/description-backfill", headers=headers, json=payload)
        assert response.status_code in (400, 422)
    assert calls == []
