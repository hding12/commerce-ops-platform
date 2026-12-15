import { expect, test } from "vitest";
import { change, dailySeries, windowStart, summarize, type Data, type Listing } from "./model";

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

test("same-start comparison and excluded pre-launch days",()=>{
  const pair=[{...a,started:day},{...b,linked:"2026-01-05"}];
  expect(windowStart(pair,true)).toBe("2026-01-05");
  expect(windowStart(pair,false)).toBe(day);
  expect(windowStart([a],true)).toBeNull();
  const d={...data,traffic:data.traffic.slice(0,1)};
  expect(summarize(d,[pair[0]!],["2026-01-03",day]).conversion).toBe(10);
});
test("direct sales only, unweighted rolling percentages would be wrong",()=>{
  const d={...data,ads:[{...data.ads[0]!,direct:1,indirect:5,clicks:2},
    {...data.ads[0]!,day:"2026-01-05",impressions:90,clicks:8,direct:0}]};
  const series=dailySeries(d,[a],[day,"2026-01-05"],2);
  expect(series[0]).toBeNull();
  expect(series[1]).toMatchObject({ctr:10,adConversion:10,clicks:10,direct:1});
  expect(change("adConversion",5,4).label).toContain("1.00 个百分点");
  expect(change("ctr",1.002,1.003).direction).toBe(0);
  expect(change("orders",4,0).label).not.toContain("%");
});
test("sampled zero stock, missing cost and multiple sizes",()=>{
  const pair=[a,{...a,sku:"other"}];
  const d={...data,listings:pair,samples:[{...a,day,price:2000,stock:0}]};
  expect(summarize(d,pair,[day])).toMatchObject({empty:1,price:2000,visits:10,contribution:null});
  expect(summarize(d,[a],[day]).empty).toBeNull();
  expect(summarize(d,[{...a,since:"2026-01-05"},pair[1]!],[day]).conversion).toBeNull();
});

test("Paris counts units by current fulfilment and never borrows ML visits",()=>{
  const paris:Listing={...a,account:"p",platform:"paris"};
  const rows=["completed","needs_action","in_transit"].map((state,i)=>({...paris,state,day,orders:["o"],units:i+1,revenue:20,cancelled:0}));
  expect(summarize({...data,listings:[paris],rows},[paris],[day])).toMatchObject({delivered:1,pending:2,transit:3,orders:1,units:6,conversion:null});
});

test("three-day traffic keeps a stable covered cohort while all sales remain visible",()=>{
  const dates=[day,"2026-01-05","2026-01-06","2026-01-07"];
  const p={...a,platform:"paris" as const,account:"p"};
  const d={...data,listings:[a,b,p],rows:[...data.rows,{...p,day,units:2,revenue:60,orders:["shared"],cancelled:0}],
    traffic:[...dates.map((day,i)=>({...a,day,visits:[5,15,80,20][i]!,orders:i===1?["o"]:[]})),data.traffic[1]!]};
  expect(summarize(d,d.listings,dates)).toMatchObject({trafficCount:1,mlCount:2,units:4,parisUnits:2,parisOrders:1,parisRevenue:60});
  const s=dailySeries(d,d.listings,dates,3);
  expect(s.slice(0,2)).toEqual([null,null]);
  expect(s[2]).toMatchObject({conversion:1,visits:100,mlOrders:1});
  expect(s[3]?.conversion).toBeCloseTo(100/115);
  expect(dailySeries(d,d.listings,dates)[0]?.visits).toBe(5);
});

test("rates use percentage points and counts use relative growth",()=>{
  expect(change("ctr",3.62,2).label).toBe("↑ 1.62 个百分点");
  expect(change("clicks",21,8).label).toBe("↑ 162.5%");
});
