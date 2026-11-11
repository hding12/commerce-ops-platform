import "./productBackLink.css";
import { useProductWorkspace } from "./productWorkspaceContext";
import { Link } from "react-router-dom";

export function ProductBackLink({ productKey }: { productKey: string }) {
  const embedded = useProductWorkspace();
  if (embedded) return null;
  return <Link className="product-back-link" to={`/products/${encodeURIComponent(productKey)}`}>返回商品资料</Link>;
}
