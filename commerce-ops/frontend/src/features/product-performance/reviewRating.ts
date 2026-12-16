export type Rating = {levels:number[]; count:number; stars:number};
export type ReviewSummary = {
  rating?:Rating|null;
  rating_pending?:boolean;
  rating_basis?:"details"|"official"|null;
  missing:number;
  partial:number;
};

export function pendingRating(data:ReviewSummary){
  return data.rating_pending ?? (!data.rating && Boolean(data.missing || data.partial));
}

export function ratingText(stars:number|null|undefined,count:number,pending:boolean){
  if(pending)return "待核对";
  return stars==null||!count?"—":"★ "+stars.toFixed(2)+" ("+count+")";
}
