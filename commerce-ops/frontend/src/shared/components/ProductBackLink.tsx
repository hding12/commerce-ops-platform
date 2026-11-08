import "./productBackLink.css";

export function ProductBackLink({ productKey }: { productKey: string }) {
  return <a className="product-back-link" href={`/products/${encodeURIComponent(productKey)}`}>返回商品资料</a>;
}
