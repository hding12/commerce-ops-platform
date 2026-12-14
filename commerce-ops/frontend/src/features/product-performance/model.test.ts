import { expect, test } from "vitest";
import { summarize, type Data, type Listing } from "./model";

const a:Listing={account:"a",platform:"ml",item:"A",sku:"1"};
const b:Listing={...a,item:"B",sku:"2"};
const day="2026-01-04";
const data:Data={warnings:[],listings:[a,b],
  rows:[a,b].map(l=>({...l,day,orders:["shared"],units:1,revenue:10,cancelled:0})),
  traffic:[a,b].map(l=>({...l,day,visits:10,orders:["shared"]})),
  ads:[a,b].map((l,i)=>({...l,day,clicks:1,impressions:i?90:10,spend:1,direct:1,indirect:null,organic:null}))};

test("deduplicate orders and calculate rates from totals",()=>{
  expect(summarize(data,[a,b],[day])).toMatchObject({orders:1,units:2,revenue:20,conversion:5,ctr:2,organic:null});
});
test("partial days, split listing and Paris do not imply zero traffic",()=>{
  expect(summarize(data,[a],[day,"2026-01-05"]).conversion).toBeNull();
  expect(summarize({...data,listings:[a,{...a,sku:"3"}]},[a],[day]).visits).toBeNull();
  expect(summarize(data,[{...b,platform:"paris",account:"p"}],[day]).ctr).toBeNull();
});
