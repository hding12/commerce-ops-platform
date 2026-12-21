from types import SimpleNamespace as NS

import pytest
from commerce_ops.application.contracts import (
    Capability, ConflictError, ExecutionContext, PermissionDeniedError, Source,
)
from commerce_ops.application.product.query import ProductQuery


def query(revision="r1"):
    def facts(key, ctx):
        return dict(revision_id="r1", styles=[], product=dict(
            product_key=key, source_description="internal",
            size_measurements=[dict(size_label="M", source={"grid_id": "private"})],
            supplementary_facts=[dict(key="test", explanation_zh="internal")],
        ))

    return ProductQuery(
        None,
        NS(list_classifications=lambda ctx: dict(
            taxonomy_version=2, items=[dict(product_key=k, category_id="test") for k in ("a", "b")])),
        NS(facts=facts),
        NS(list=lambda k, ctx: dict(product_key=k, current_product_revision_id=revision,
                                    items=[dict(kind="uniform", basis_evidence="internal")])),
        NS(query=lambda k, ctx: NS(to_public=lambda: dict(product_key=k, revision_id="r1", styles=[]))),
        NS(list=lambda k, ctx: ()),
        NS(list=lambda k, ctx: ()),
    )


def test_ordered_batch_and_conflict():
    ctx = ExecutionContext("synthetic", Source.WEB, frozenset({Capability.READ}))
    data = query().details(["b", "a"], ctx)
    assert [row["product"]["product_key"] for row in data["items"]] == ["b", "a"]
    assert "internal" not in str(data) and "private" not in str(data)
    assert data["items"][0]["product"]["size_measurements"] == [{"size_label": "M"}]
    with pytest.raises(ConflictError):
        query("r2").details(["b", "a"], ctx)


def test_denied_before_service_calls():
    ctx = ExecutionContext("synthetic", Source.WEB, frozenset())
    with pytest.raises(PermissionDeniedError):
        query().search(ctx)
    with pytest.raises(PermissionDeniedError):
        query().details(["a"], ctx)
    with pytest.raises(PermissionDeniedError):
        query().preview("a", "0" * 64, ctx)
