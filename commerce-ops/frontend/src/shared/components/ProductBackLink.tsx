import "./productBackLink.css";
import { Link } from "react-router-dom";

export function ProductBackLink({ productKey }: { productKey: string }) {
  return <Link className="product-back-link" to={`/products/${encodeURIComponent(productKey)}`}>返回商品资料</Link>;
}
