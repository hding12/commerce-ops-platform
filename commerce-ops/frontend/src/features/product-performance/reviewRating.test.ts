import {describe,expect,it} from "vitest";
import {pendingRating,ratingText} from "./reviewRating";

describe("ML 评分展示",()=>{
  it("官方评分可用时，缺少公开明细不影响总分",()=>{
    const rating={levels:[0,1,0,1,4],count:6,stars:4.33};
    const pending=pendingRating({rating,missing:0,partial:3});
    expect(ratingText(rating.stars,rating.count,pending)).toBe("★ 4.33 (6)");
  });
  it("区分暂无评分和无法确认汇总，不将明细数当成评分数",()=>{
    expect(ratingText(null,0,false)).toBe("—");
    expect(ratingText(null,3,pendingRating({missing:0,partial:1}))).toBe("待核对");
    expect(pendingRating({rating_pending:true,missing:0,partial:0})).toBe(true);
  });
});
