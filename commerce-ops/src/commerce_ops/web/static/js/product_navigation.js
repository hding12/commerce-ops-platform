// 商品旧锚点兼容：仅商品资料页加载此模块，图片工作区的 hash 不受影响。
const path = window.location.pathname;
if (/^\/products\/[^/]+$/.test(path)) {
  const redirectLegacyHash = () => {
    const target = {
      "#detail-styles": "/styles",
      "#detail-channels": "/channels",
    }[window.location.hash];
    if (!target) return;
    if (target === "/channels" && !globalThis.document?.querySelector('a[href$="/channels"]')) return;
    window.location.replace(`${path}${target}${window.location.search}`);
  };
  redirectLegacyHash();
  window.addEventListener("hashchange", redirectLegacyHash);
}
