import json
from argparse import ArgumentParser
from types import SimpleNamespace
import pytest
from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.cli.channel_stock import channel_stock_command
from test_direct_channel_stock import setup, context
from commerce_ops.application.contracts import Capability


def test_cli_uses_same_application_and_idempotent_confirmation(tmp_path,capsys):
    service,gateway,_=setup(tmp_path)
    ctx=context('admin',{Capability.READ,Capability.PRODUCT_WRITE,Capability.CHANNEL_PUBLISH})
    command=channel_stock_command(lambda:(ctx,service,SimpleNamespace()))
    parser=ArgumentParser();command.configure(parser)
    payload=tmp_path/'input.json'
    payload.write_text(json.dumps({'targets':[{'item_id':'MLC2','quantity':0,'expected_quantity':2}],'reason':'synthetic zero'}))
    assert command.handler(parser.parse_args(['preview','--account','acct-1','--input',str(payload),'--idempotency-key','cli-preview']))==0
    plan=json.loads(capsys.readouterr().out)['data']
    args=parser.parse_args(['confirm','--account','acct-1','--plan-id',plan['plan_id'],'--expected-version',str(plan['version']),'--idempotency-key','cli-confirm'])
    assert command.handler(args)==0
    assert json.loads(capsys.readouterr().out)['data']['status']=='SUCCEEDED'
    assert command.handler(args)==0
    assert len(gateway.writes)==1


def test_cli_rejects_extra_input_fields_before_application(tmp_path):
    service,gateway,_=setup(tmp_path)
    ctx=context('admin',{Capability.READ,Capability.PRODUCT_WRITE})
    command=channel_stock_command(lambda:(ctx,service,SimpleNamespace()))
    parser=ArgumentParser();command.configure(parser)
    payload=tmp_path/'input.json';payload.write_text('{"targets":[],"payload":{}}')
    with pytest.raises(InvalidArgumentError):
        command.handler(parser.parse_args(['read','--account','acct-1','--input',str(payload)]))
    assert not gateway.writes
