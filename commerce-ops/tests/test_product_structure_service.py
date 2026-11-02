"""真实临时 Runtime 中的结构追加、重放与边界验证。"""
from dataclasses import replace
from types import SimpleNamespace
import pytest
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.product.structure import ArchiveVariantCommand, StructureCreateCommand
from commerce_ops.cli.structure_composition import build_product_structure_service
from commerce_ops.application.intake.generic_adapter import build_generic_definition
from core.product_types import ProductTypeRegistry


def fixture(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT",raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT",raising=False)
    from support.product_catalog_browser_fixture import build_fixture_runtime
    runtime, app = build_fixture_runtime(data_root=str(tmp_path),demo_identity=False)
    runtime._maintenance_gate = SimpleNamespace(require_write_allowed=lambda *args:None)
    definition = replace(build_generic_definition(product_type_key="calzado-deportivo",name_es="Calzado",name_zh="鞋服",sku_category_code="CAL"),adapter_version="1.0")
    registry = ProductTypeRegistry((definition,))
    service = build_product_structure_service(runtime,registry)
    return runtime, app, service


def context(key):
    return ExecutionContext(actor="bob",source=Source.WEB,capabilities=frozenset({Capability.READ,Capability.PRODUCT_WRITE}),idempotency_key=key)


def test_facts_route_is_optional_for_legacy_structure_service_protocol():
    from commerce_ops.web.api.product_structure import create_product_structure_router

    class LegacyStructureService:
        def options(self, product_key, context): return {}
        def create(self, command, context): return {}
        def expand_sizes(self, command, context): return {}
        def configure_sizes(self, command, context): return {}
        def archive_variant(self, command, context): return {}

    router = create_product_structure_router(LegacyStructureService())
    names = {route.name for route in router.routes}
    assert "product-structure:options" in names
    assert "product-structure:facts" not in names


def test_real_add_variant_style_and_idempotent_replay(tmp_path,monkeypatch):
    runtime,app,service=fixture(tmp_path,monkeypatch)
    key="calzas-rojas"
    options=service.options(key,context("read"))
    original=service._reader.get(key,options["revision_id"])
    old_snapshot=runtime.revision_files.get(key,options["revision_id"])
    image=runtime.product_gallery.list(key)[0].sha256
    command=StructureCreateCommand(product_key=key,expected_revision_id=options["revision_id"],kind="variant",
        style_id=options["styles"][0]["style_id"],name_es="Rojo XL",dimensions={"color":"rojo","size":"xl"},media_sha256=(image,))
    result=service.create(command,replace(context("add-variant"),request_id="first-http-request"))
    assert result.mutation.replayed is False
    assert runtime.inventory_ledger.get_balance(result.allocation.assignments[0].internal_sku).on_hand == 0
    from commerce_ops.cli.inventory_composition import _InventoryWorkspaceSkuOverlay
    overlay = _InventoryWorkspaceSkuOverlay(revision_reader=service._reader,sku_registry=service._sku)
    historical = overlay.get(key, options["revision_id"])
    assert len(historical.styles[0].variants) == len(original.styles[0].variants)
    assert service.create(command,replace(context("add-variant"),request_id="retry-http-request")).mutation.replayed is True
    updated=service._reader.get(key,result.mutation.revision_id)
    assert updated.styles[0].variants[:-1] == original.styles[0].variants
    assert updated.styles[0].variants[-1].name.value == "Rojo XL"
    assert runtime.revision_files.get(key,options["revision_id"]) == old_snapshot
    current=service._sku.get_product_allocation(key)
    assert len(current.assignments) == len(original.styles[0].variants)+1
    next_command=StructureCreateCommand(product_key=key,expected_revision_id=result.mutation.revision_id,
        kind="style",name_es="Diseño floral",variant_name_es="Azul floral",dimensions={"color":"azul","size":"m"},media_sha256=(image,))
    second=service.create(next_command,context("add-style"))
    final=service._reader.get(key,second.mutation.revision_id)
    assert len(final.styles)==2
    assert final.styles[-1].name.value=="Diseño floral"
    assert service.create(next_command,context("add-style")).mutation.replayed


def test_create_rejects_equivalent_one_size_alias_after_existing_creation(tmp_path, monkeypatch):
    from commerce_ops.application.contracts.errors import CommerceOpsError
    runtime, _, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = runtime.revision_metadata_repository.latest(key)
    image = runtime.product_gallery.list(key)[0].sha256
    first = service.create(StructureCreateCommand(
        product_key=key, expected_revision_id=before.revision_id,
        kind="variant", style_id="style-calzas", name_es="Azul única",
        dimensions={"color": "azul", "size": "one_size"},
        media_sha256=(image,),
    ), context("create-one-size"))
    with pytest.raises(CommerceOpsError) as caught:
        service.create(StructureCreateCommand(
            product_key=key, expected_revision_id=first.mutation.revision_id,
            kind="variant", style_id="style-calzas", name_es="Azul talla única",
            dimensions={"color": "azul", "size": "única"},
            media_sha256=(image,),
        ), context("create-one-size-alias"))
    assert caught.value.details["reason"] == "duplicate_identity"


def test_create_rejects_equivalent_alias_when_existing_variant_is_archived(tmp_path, monkeypatch):
    from commerce_ops.application.contracts.errors import CommerceOpsError
    runtime, _, service = fixture(tmp_path, monkeypatch)
    key = "calzas-rojas"
    before = runtime.revision_metadata_repository.latest(key)
    image = runtime.product_gallery.list(key)[0].sha256
    first = service.create(StructureCreateCommand(
        product_key=key, expected_revision_id=before.revision_id,
        kind="variant", style_id="style-calzas", name_es="Azul única",
        dimensions={"color": "azul", "size": "one_size"},
        media_sha256=(image,),
    ), context("archive-one-size-create"))
    archived = service.archive_variant(ArchiveVariantCommand(
        product_key=key, expected_revision_id=first.mutation.revision_id,
        variant_id=first.variant_id, change_reason="replace alias",
    ), context("archive-one-size"))
    with pytest.raises(CommerceOpsError) as caught:
        service.create(StructureCreateCommand(
            product_key=key, expected_revision_id=archived.mutation.revision_id,
            kind="variant", style_id="style-calzas", name_es="Azul talla única",
            dimensions={"color": "azul", "size": "talla única"},
            media_sha256=(image,),
        ), context("create-archived-one-size-alias"))
    assert caught.value.details["reason"] == "duplicate_identity"


@pytest.mark.parametrize('change,reason',[
    ({'kind':'style','name_es':' Ｃａｌｚａ   ｂａｓｅ ','variant_name_es':'Nuevo'},'duplicate_style_name'),
    ({'dimensions':{'color':'rojo','size':'s'}},'duplicate_identity'),
    ({'media_sha256':('0'*64,)},'media_reference_missing'),
    ({'dimensions':{'color':' ROJO ','size':' S '}},'duplicate_identity'),
    ({'fields':{'product:unknown':'x'}},'unknown_field'),
])
def test_invalid_structure_is_rejected_without_new_revision(tmp_path,monkeypatch,change,reason):
    from commerce_ops.application.contracts.errors import CommerceOpsError
    runtime,app,service=fixture(tmp_path,monkeypatch)
    before=runtime.revision_metadata_repository.latest('calzas-rojas')
    image=runtime.product_gallery.list('calzas-rojas')[0].sha256
    command=StructureCreateCommand(product_key='calzas-rojas',expected_revision_id=before.revision_id,
        kind='variant',style_id='style-calzas',name_es='Rojo XL',dimensions={'color':'rojo','size':'xl'},media_sha256=(image,))
    if change.get('kind')=='style':change={**change,'style_id':None}
    with pytest.raises(CommerceOpsError) as caught:service.create(replace(command,**change),context('bad'))
    assert caught.value.details['reason']==reason
    assert runtime.revision_metadata_repository.latest('calzas-rojas')==before


def test_api_permissions_gate_and_safe_validation(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.product_structure import create_product_structure_router
    from commerce_ops.application.contracts import PermissionDeniedError
    runtime,app,service=fixture(tmp_path,monkeypatch)
    app.include_router(create_product_structure_router(service))
    key='calzas-rojas';before=runtime.revision_metadata_repository.latest(key)
    body={'expected_revision_id':before.revision_id,'kind':'variant','style_id':'style-calzas',
        'name_es':'Azul XL','dimensions':{'color':'azul','size':'xl'},'media_sha256':[runtime.product_gallery.list(key)[0].sha256]}
    def headers(actor):return {'X-Authenticated-User':actor,'Origin':'http://testserver','X-CSRF-Token':app.state.csrf.issue(actor=actor,host='testserver'),'Idempotency-Key':'api-structure'}
    with TestClient(app) as client:
        url=f'/api/v1/products/{key}/structure'
        assert client.get(url+'/options',headers=headers('bob')).status_code==200
        response = client.get(url+'/facts',headers=headers('bob'))
        assert response.status_code == 200
        facts = response.json()['data']
        assert facts['revision_id'] == before.revision_id
        assert facts['product']['product_key'] == key
        from commerce_ops.application.contracts.dto import as_public
        product = service._reader.get(key, before.revision_id)
        assert facts['product']['fields'] == {key: as_public(value) for key, value in product.fields.items()}
        assert set(facts['product']) == {
            'product_id', 'product_key', 'name', 'status', 'product_type_key',
            'adapter_version', 'fields', 'supplementary_facts', 'size_measurements',
        }
        assert facts['product']['supplementary_facts'] == []
        assert facts['product']['size_measurements'] == []
        assert facts['styles']
        for style in facts['styles']:
            assert {'style_id', 'style_key', 'name', 'status', 'fields', 'variants'} == set(style)
            domain_style = next(item for item in product.styles if item.style_id == style['style_id'])
            assert style['fields'] == {key: as_public(value) for key, value in domain_style.fields.items()}
            for variant in style['variants']:
                assert {'variant_id', 'variant_key', 'name', 'status', 'dimensions', 'fields'} == set(variant)
                assert set(variant['dimensions']) == {'color', 'size'}
                domain_variant = next(item for item in domain_style.variants if item.variant_id == variant['variant_id'])
                assert variant['fields'] == {key: as_public(value) for key, value in domain_variant.fields.items()}
        assert 'source_description' not in response.text
        assert 'supplementary_facts' in response.text
        assert '/private/' not in response.text
        assert client.post(url,json=body,headers=headers('alice')).status_code==403
        assert client.post(url,content='{',headers=headers('bob')).status_code==400
        class Blocked:
            def require_write_allowed(self,*args):raise PermissionDeniedError('maintenance',details={'reason':'maintenance_read_only'})
        service._gate=Blocked()
        assert client.post(url,json=body,headers=headers('bob')).status_code==403
    assert runtime.revision_metadata_repository.latest(key)==before


@pytest.mark.parametrize("kind,raw,expected", [
    ("boolean", "false", False),
    ("integer", "12", 12),
    ("measurement", {"amount":"81.5","unit":"cm"}, "81.5"),
    ("range", {"minimum":"81","maximum":"96","unit":"cm"}, "96"),
    ("multi_enum", ["azul","rojo"], ("azul","rojo")),
])
def test_structured_fields_preserve_user_values(kind,raw,expected):
    from commerce_ops.application.product.structure import _typed_field_value
    from core.v2 import FormalText
    definition=SimpleNamespace(field_type=SimpleNamespace(value=kind),field_key="fact",
        constraints=SimpleNamespace(options=tuple(SimpleNamespace(code=c,label_es=FormalText(c)) for c in ("azul","rojo"))))
    value=_typed_field_value(raw,definition).value
    if kind=="measurement": assert value.amount.text==expected and value.unit_code=="cm"
    elif kind=="range": assert value.maximum.text==expected and value.minimum.text=="81"
    elif kind=="multi_enum": assert tuple(i.code for i in value.items)==expected
    else: assert value==expected


def test_boolean_field_does_not_coerce_numbers():
    from commerce_ops.application.product.structure import _typed_field_value
    from commerce_ops.application.contracts import InvalidArgumentError
    definition=SimpleNamespace(field_type=SimpleNamespace(value="boolean"),field_key="fact")
    with pytest.raises(InvalidArgumentError): _typed_field_value(1,definition)


@pytest.mark.parametrize("kind,raw", [
    ("decimal",1.2),
    ("measurement",{"amount":1.2,"unit":"cm"}),
    ("duration",{"amount":1.2,"unit":"s"}),
    ("range",{"minimum":"1","maximum":1.2,"unit":"cm"}),
])
def test_precise_fields_reject_binary_floats(kind,raw):
    from commerce_ops.application.product.structure import _typed_field_value
    from commerce_ops.application.contracts import InvalidArgumentError
    definition=SimpleNamespace(field_type=SimpleNamespace(value=kind),field_key="fact")
    with pytest.raises(InvalidArgumentError): _typed_field_value(raw,definition)
