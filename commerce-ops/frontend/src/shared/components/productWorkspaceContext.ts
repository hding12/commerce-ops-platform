import { createContext, useContext } from "react";
export const ProductWorkspaceContext = createContext(false);
export const useProductWorkspace = () => useContext(ProductWorkspaceContext);

import type { ProductDetail } from "../../features/product-profile/productProfileDomain";
export const ProductIdentityContext = createContext<((detail: ProductDetail) => void) | null>(null);
export const useProductIdentity = () => useContext(ProductIdentityContext);
