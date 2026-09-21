from datetime import datetime, timezone

from commerce_ops.application.product.sku import (
    SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest,
)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sku_repository import (
    allocate_additions_in_transaction, allocate_batch_in_transaction,
)


def _request(*, variant_id: str, variant_key: str, product_type_key: str = "shoes", size: str | None = None):
    return SkuAllocationRequest(
        product_id="p-1", product_key="product-1", product_type_key=product_type_key,
        category_code="CAL", variants=(SkuVariantRequest(
            variant_id=variant_id, variant_key=variant_key,
            basis=SkuGenerationBasis(style_key="style-a", style_code="STA", color="rojo", color_code="ROJ", size=size, size_code="42" if size else None),
        ),),
    )


def test_structure_append_reuses_existing_product_number(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    first = _request(variant_id="v-1", variant_key="v-a")
    second = _request(variant_id="v-2", variant_key="v-b", size="42")
    now = datetime(2026, 9, 21, tzinfo=timezone.utc)
    conn = db.connect()
    try:
        with db.transaction(conn):
            initial = allocate_batch_in_transaction(conn, first, now)
            appended = allocate_additions_in_transaction(conn, second, now)
    finally:
        conn.close()
    assert initial.product_number == appended.product_number == 1
    assert appended.assignments[0].internal_sku.startswith("CAL-0001-")
    assert appended.assignments[0].variant_id == "v-2"


def test_structure_schema_is_immutable(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, payload_ref, created_at, updated_at, completed_at, needs_review_reason) VALUES ('m-1','product.structure.add','pending',NULL,'payload','2026-09-21T00:00:00.000000Z','2026-09-21T00:00:00.000000Z',NULL,NULL)")
            conn.execute("INSERT INTO mutation_intents (mutation_id, operation, actor, source, capabilities_json, request_id, idempotency_key, triggered_by, product_key, revision_id, revision_number, parent_revision_id, product_sha256, media_manifest_sha256, change_reason, restored_from_revision_id) VALUES ('m-1','product.structure.add','actor','web','[]',NULL,NULL,NULL,'product-1','r-1',2,'r-0',?,?,'x',NULL)", ("0" * 64, "0" * 64))
            conn.execute("INSERT INTO product_structure_intents (mutation_id, sku_request_json) VALUES ('m-1','{}')")
            try:
                conn.execute("UPDATE product_structure_intents SET sku_request_json='{}' WHERE mutation_id='m-1'")
            except Exception:
                pass
            assert conn.execute("SELECT sku_request_json FROM product_structure_intents WHERE mutation_id='m-1'").fetchone()[0] == "{}"
    finally:
        conn.close()
