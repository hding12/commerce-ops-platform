import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
const source = fs.readFileSync(new URL('../../src/commerce_ops/web/static/js/channel_progress.js', import.meta.url),'utf8');
const {latestPublicationRows, groupedPublicationIssues} = await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
const row = (id, created, extra={}) => ({role:'publish',submission:{submission_id:id,listing_key:'listing',channel_account_key:'account',created_at:created,...extra}});
test('retry descendant wins even when old reconciliation finishes later',()=>{
 const old=row('old','2026-01-01',{updated_at:'2026-01-09'});
 const child=row('child','2026-01-02',{resubmits_submission_id:'old'});
 assert.equal(latestPublicationRows([child,old])[0].publish.submission.submission_id,'child');
});
test('job attempt count does not increase publication unit count',()=>{
 const a=row('a','2026-01-01');
 assert.equal(latestPublicationRows([a,a]).length,1);
 assert.equal(latestPublicationRows([a,row('b','2026-01-02',{channel_account_key:'other'})]).length,2);
});
test('description stays separate and exact errors group regardless of SKU',()=>{
 const a=row('a','2026-01-01',{latest_attempt:{error_code:'config',validation_errors:[{sku_seller:'sku-a',type:'product',message:'category mismatch'}]}});
 const b=row('b','2026-01-01',{listing_key:'second',latest_attempt:{error_code:'config',validation_errors:[{sku_seller:'sku-b',type:'product',message:'category mismatch'}]}});
 const desc={...row('description','2026-01-02'),role:'description'};
 const items=latestPublicationRows([a,b,desc]);
 assert.equal(items.length,2);
 const issues=groupedPublicationIssues(items,()=> 'failed');
 assert.equal(issues.length,2);
 assert.equal(issues.find(x=>x.role==='publish').rows.length,2);
});
