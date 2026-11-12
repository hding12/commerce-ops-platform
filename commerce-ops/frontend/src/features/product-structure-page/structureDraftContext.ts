import { createContext, useContext, useEffect } from "react";
export const StructureDraftContext = createContext<((key: string, dirty: boolean) => void) | null>(null);
export function useStructureDraft(key: string, dirty: boolean) {
  const report = useContext(StructureDraftContext);
  useEffect(() => { report?.(key, dirty); return () => report?.(key, false); }, [report, key, dirty]);
}

export const StructureSourceContext = createContext<((variantId: string) => void) | null>(null);
