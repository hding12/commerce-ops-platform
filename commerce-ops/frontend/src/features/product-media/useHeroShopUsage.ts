import { heroUpdatePath, usageEnvelope } from "./heroShopUpdates";
import { useEffect, useState } from "react";
import { ApiError, apiRequest } from "../../shared/api/client";
import { parseProductChannelIndex, type ProductChannelIndex } from "../product-channels/productChannelsDomain";
export function useHeroShopUsage(productKey: string, enabled: boolean) {
  const [state, setState] = useState<{ productKey: string; index?: ProductChannelIndex; error?: string }>({ productKey });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    void Promise.all([
      apiRequest(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`, { signal: controller.signal }),
      apiRequest(`${heroUpdatePath(productKey)}/usage`, { signal: controller.signal, schema: usageEnvelope }),
    ]).then(([payload,updates]) => {
      if (controller.signal.aborted) return;
      const index = parseProductChannelIndex(payload, productKey);
      if (!index) throw new Error("invalid projection");
      setState({ productKey, index: {...index,hero_updates:updates.data.records} });
    }).catch(error => {
      if (!controller.signal.aborted) setState({ productKey, error: error instanceof ApiError && error.status === 403 ? "没有查看店铺关联的权限" : "店铺关联读取失败" });
    });
    return () => controller.abort();
  }, [productKey, enabled, attempt]);
  return { ...(state.productKey === productKey ? state : { productKey }), retry: () => { setState({ productKey }); setAttempt(n => n + 1); } };
}
