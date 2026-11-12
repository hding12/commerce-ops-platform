import type { AnchorHTMLAttributes } from "react";
import { Link, useInRouterContext } from "react-router-dom";
/** Keep embedded tasks in the workspace; standalone sections retain native links. */
export function TaskLink({ href = "", ...props }: AnchorHTMLAttributes<HTMLAnchorElement>) {
  const routed = useInRouterContext();
  return routed && href.startsWith("/") ? <Link to={href} {...props} /> : <a href={href} {...props} />;
}
