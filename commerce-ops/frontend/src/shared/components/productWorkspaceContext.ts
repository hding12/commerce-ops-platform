import { createContext, useContext } from "react";
export const ProductWorkspaceContext = createContext(false);
export const useProductWorkspace = () => useContext(ProductWorkspaceContext);

import type { ProductDetail } from "../../features/product-profile/productProfileDomain";
export type ProductIdentityState = {
  detail: ProductDetail | null;
  status: "pending" | "ready" | "error";
  setDetail: (detail: ProductDetail | null) => void;
  refresh: () => Promise<boolean>;
};
export const ProductIdentityContext = createContext<ProductIdentityState | null>(null);
export const useProductIdentity = () => useContext(ProductIdentityContext);
