from dataclasses import replace
from types import SimpleNamespace

import pytest
from core.v2 import (ItemStatus, Product, ProductStatus, SkuBasis, SkuRef,
                     Style, Variant, VariantDims)
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.product.variant_dimensions import VariantDimensionsCommand
from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.application.product.variant_dimensions import _check_media_regroup
from core.v2.media_identity import media_group_id
from support.product_catalog_browser_fixture import _seed_revision, build_fixture_runtime


def _ctx(key, write=True):
    caps={Capability.READ}
    if write: caps.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(actor="synthetic-admin",source=Source.CLI,capabilities=frozenset(caps),idempotency_key=key)

def _fixture(tmp_path,monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT",raising=False); monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT",raising=False)
    runtime,_=build_fixture_runtime(data_root=str(tmp_path),demo_identity=False)
    runtime._maintenance_gate=SimpleNamespace(require_write_allowed=lambda *args:None)
    sku=SkuRef("CAL-0007-ROJ-S",SkuBasis("DEFAULT","rojo","s"))
    default=Variant("default","DEFAULT",name="DEFAULT",dimensions=VariantDims())
    v=Variant("v1","rojo-s",name="Rojo S",dimensions=VariantDims("rojo","s"),sku=sku)
    other=Variant("v2","azul-s",name="Azul S",dimensions=VariantDims("azul","s"),sku=SkuRef("CAL-0007-AZU-S",SkuBasis("DEFAULT","azul","s")))
    p=Product("p","dimension-product","Producto",product_type_key="ai-unclassified",adapter_version="0.3.0",styles=(Style("st","DEFAULT",name="Camisa",variants=(default,v,other)),))
    _seed_revision(runtime,p,revision_id="dimensions-r1",revision_number=1)
    _,service=build_product_fact_mutation_services(runtime,load_intake_product_types())
    return runtime,service,p,v

def _cmd(p, dims, rev="dimensions-r1"):
    return VariantDimensionsCommand(p.product_key,"v1",rev,dims,"Corrección autorizada")

def test_update_preserves_sku_basis_and_replays_idempotently(tmp_path,monkeypatch):
    runtime,service,p,old=_fixture(tmp_path,monkeypatch)
    cmd=_cmd(p,{"color":"verde"})
    first=service.update(cmd,_ctx("dimensions-once")); replay=service.update(cmd,_ctx("dimensions-once"))
    assert first.mutation.replayed is False and replay.mutation.replayed is True
    latest=runtime.revision_metadata_repository.latest(p.product_key)
    updated=ProductCoreRevisionAdapter(runtime.revision_files).get(p.product_key,latest.revision_id)
    v=next(v for v in updated.styles[0].variants if v.variant_id=="v1")
    assert v.variant_id==old.variant_id and v.variant_key==old.variant_key
    assert v.dimensions==VariantDims("verde","s") and v.sku==old.sku
    assert next(v for v in updated.styles[0].variants if v.variant_id=="v2")==p.styles[0].variants[2]

def test_dimensions_partial_null_domain_duplicate_and_cas(tmp_path,monkeypatch):
    runtime,service,p,_=_fixture(tmp_path,monkeypatch)
    out=service.update(_cmd(p,{"size":None}),_ctx("clear-size"))
    assert out.size is None and out.color=="rojo"
    with pytest.raises(CommerceOpsError): service.update(_cmd(p,{"color":"azul","size":"s"},out.mutation.revision_id),_ctx("duplicate"))
    with pytest.raises(CommerceOpsError): service.update(_cmd(p,{"color":"verde"}),_ctx("stale"))
    with pytest.raises(CommerceOpsError): service.update(_cmd(p,{"color":"verde"}),_ctx("clear-size",write=False))
    with pytest.raises(CommerceOpsError) as idem:
        service.update(_cmd(p,{"color":"verde"},out.mutation.revision_id),_ctx("clear-size"))
    assert idem.value.details["reason"]=="duplicate_mutation_id"
    with pytest.raises(CommerceOpsError):
        service.update(VariantDimensionsCommand(p.product_key,"missing","dimensions-r1",{"color":"verde"},"unknown"),_ctx("missing"))

def test_archived_product_rejects_dimensions_write(tmp_path,monkeypatch):
    runtime,service,p,_=_fixture(tmp_path,monkeypatch)
    archived=replace(p,status=ProductStatus.ARCHIVED)
    _seed_revision(runtime,archived,revision_id="dimensions-archived",revision_number=2,parent_revision_id="dimensions-r1")
    command=_cmd(archived,{"color":"verde"},"dimensions-archived")
    with pytest.raises(CommerceOpsError) as err: service.update(command,_ctx("archived"))
    assert err.value.details["reason"]=="archived"

def test_command_rejects_bad_dimension_shapes_and_freezes_input():
    dims={"color":"verde"}; command=VariantDimensionsCommand("p","v","r",dims,"reason"); dims["color"]="azul"
    assert command.dimensions["color"]=="verde"
    with pytest.raises(TypeError): command.dimensions["color"]="rojo"
    for value in ({}, {"other":"x"}, {"color":False}, {"color":"x","size":4}):
        with pytest.raises(CommerceOpsError): VariantDimensionsCommand("p","v","r",value,"reason")

def test_default_variant_domain_rule_rejects_dimensions_update(tmp_path,monkeypatch):
    runtime,service,p,_=_fixture(tmp_path,monkeypatch)
    command=VariantDimensionsCommand(p.product_key,"default","dimensions-r1",{"color":"verde"},"not allowed")
    with pytest.raises(CommerceOpsError): service.update(command,_ctx("default-update"))

def test_color_change_rejects_shared_media_group_binding_but_allows_variant_media():
    p=Product("p","media-product","Producto",product_type_key="ai-unclassified",adapter_version="0.3.0",styles=(Style("st","DEFAULT",name="Base",variants=(Variant("base","DEFAULT",name="DEFAULT"),Variant("v1","v1",dimensions=VariantDims("rojo","s")))),))
    style=p.styles[0]; old=style.variants[1]; changed=replace(old,dimensions=VariantDims("verde","s"))
    group=media_group_id(style.style_id,old)
    hero=SimpleNamespace(group_bindings=(SimpleNamespace(media_group_id=group),))
    with pytest.raises(CommerceOpsError) as err:
        _check_media_regroup(p,style,old,changed,SimpleNamespace(list=lambda key:(hero,)))
    assert err.value.details["reason"]=="shared_media_regroup_required"
    _check_media_regroup(p,style,old,changed,SimpleNamespace(list=lambda key:()))


@pytest.mark.parametrize("with_sibling", [False, True])
def test_shared_detail_color_correction_detaches_without_changing_images(tmp_path,monkeypatch,with_sibling):
    from core.v2 import MediaRef
    runtime,service,p,old=_fixture(tmp_path,monkeypatch)
    refs=(MediaRef('a'*64,'one.png'),MediaRef('b'*64,'two.png'))
    group=media_group_id('st',old)
    sibling=Variant('v3','rojo-m',dimensions=VariantDims('rojo','m'))
    shared=replace(p,styles=(replace(p.styles[0],variants=(*p.styles[0].variants,*((sibling,) if with_sibling else ())),shared_detail_media={group:refs}),))
    _seed_revision(runtime,shared,revision_id='shared-r1',revision_number=2,parent_revision_id='dimensions-r1')
    command=_cmd(shared,{'color':'verde'},'shared-r1')
    result=service.update(command,_ctx('shared-correct-once'))
    reader=ProductCoreRevisionAdapter(runtime.revision_files)
    current=reader.get(p.product_key,result.mutation.revision_id)
    before=reader.get(p.product_key,'shared-r1')
    changed=next(v for v in current.styles[0].variants if v.variant_id=='v1')
    assert changed.detail_media_refs==refs and changed.sku==old.sku
    assert changed.dimensions==VariantDims('verde','s')
    assert media_group_id('st',changed) not in current.styles[0].shared_detail_media
    assert current.styles[0].shared_detail_media==before.styles[0].shared_detail_media
    assert tuple(v for v in current.styles[0].variants if v.variant_id!='v1')==tuple(v for v in before.styles[0].variants if v.variant_id!='v1')
    assert service.update(command,_ctx('shared-correct-once')).mutation.replayed
    assert reader.get(p.product_key,'shared-r1')==before


@pytest.mark.parametrize('target_shared',[False,True])
def test_target_colour_images_conflict_is_not_overwritten(tmp_path,monkeypatch,target_shared):
    from core.v2 import MediaRef
    runtime,service,p,old=_fixture(tmp_path,monkeypatch)
    source=(MediaRef('a'*64),);target=(MediaRef('b'*64),)
    other=replace(p.styles[0].variants[2],dimensions=VariantDims('verde','m'),detail_media_refs=target)
    groups={media_group_id('st',old):source}
    if target_shared:groups[media_group_id('st',other)]=target
    shared=replace(p,styles=(replace(p.styles[0],variants=(p.styles[0].variants[0],old,other),shared_detail_media=groups),))
    _seed_revision(runtime,shared,revision_id='target-r1',revision_number=2,parent_revision_id='dimensions-r1')
    with pytest.raises(CommerceOpsError) as error:
        service.update(_cmd(shared,{'color':'verde'},'target-r1'),_ctx('conflicting-group'))
    assert error.value.details['reason']=='shared_media_target_conflict'
    assert runtime.revision_metadata_repository.latest(p.product_key).revision_id=='target-r1'


def test_equal_target_shared_images_are_preserved(tmp_path,monkeypatch):
    from core.v2 import MediaRef
    runtime,service,p,old=_fixture(tmp_path,monkeypatch)
    refs=(MediaRef('a'*64),MediaRef('b'*64))
    other=replace(p.styles[0].variants[2],dimensions=VariantDims('verde','m'))
    groups={media_group_id('st',old):refs,media_group_id('st',other):refs}
    shared=replace(p,styles=(replace(p.styles[0],variants=(p.styles[0].variants[0],old,other),shared_detail_media=groups),))
    _seed_revision(runtime,shared,revision_id='equal-r1',revision_number=2,parent_revision_id='dimensions-r1')
    result=service.update(_cmd(shared,{'color':'verde'},'equal-r1'),_ctx('equal-group'))
    updated=ProductCoreRevisionAdapter(runtime.revision_files).get(p.product_key,result.mutation.revision_id)
    assert updated.styles[0].shared_detail_media==groups
    assert all(v.detail_media_refs==refs for v in updated.styles[0].variants[1:])
    assert updated.styles[0].variants[2]==shared.styles[0].variants[2]
