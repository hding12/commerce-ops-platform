import type { PendingUpload } from "./productMediaDomain";

const target = 500 * 1024;

// Leave animation, indexed images, high bit depth and unusually large inputs
// to the original server validation path. Never flatten transparent pixels.
async function canEncode(file: File) {
  if (file.size <= target || typeof createImageBitmap !== "function") return false;
  if (file.type === "image/jpeg") {
    const sig = new Uint8Array(await file.slice(0, 3).arrayBuffer());
    return sig[0] === 255 && sig[1] === 216 && sig[2] === 255;
  }
  if (file.type !== "image/png") return false;
  const view = new DataView(await file.slice(0, 65536).arrayBuffer());
  if (view.getUint32(0) !== 0x89504e47 || view.getUint32(4) !== 0x0d0a1a0a ||
      view.getUint8(24) !== 8 || ![2, 6].includes(view.getUint8(25)) ||
      view.getUint32(16) * view.getUint32(20) > 12_000_000) return false;
  for (let offset = 8; offset + 8 <= view.byteLength; offset += view.getUint32(offset) + 12) {
    const chunk = view.getUint32(offset + 4);
    if (chunk === 0x6163544c) return false; // acTL
    if (chunk === 0x49444154) return true; // IDAT
  }
  return false;
}

export async function prepareHero(file: File, fixedQuality?: number): Promise<{file: File; quality?: number}> {
  let bitmap: ImageBitmap | undefined;
  let canvas: HTMLCanvasElement | undefined;
  try {
    if (!await canEncode(file)) return {file};
    bitmap = await createImageBitmap(file);
    const {width, height} = bitmap;
    if (width > height || width * height > 12_000_000) return {file};
    canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d", {willReadFrequently: file.type === "image/png"});
    if (!ctx) return {file};
    ctx.drawImage(bitmap, 0, 0);
    if (file.type === "image/png") {
      const {data} = ctx.getImageData(0, 0, width, height);
      for (let i = 3; i < data.length; i += 4) if (data[i] !== 255) return {file};
    }
    for (const quality of fixedQuality ? [fixedQuality] : [0.92, 0.84]) {
      const blob = await new Promise<Blob | null>(resolve => canvas!.toBlob(resolve, "image/jpeg", quality));
      if (!blob || blob.type !== "image/jpeg") return {file};
      if (blob.size > target && quality > 0.84 && !fixedQuality) continue;
      if (blob.size > 0 && blob.size < file.size * 0.85) {
        const name = file.name.replace(/\.[^.]+$/, "") + ".jpg";
        return { file: new File([blob], name, { type: blob.type }), quality };
      }
    }
  } catch {
    // Unsupported browser or decoding failure. A retry must still match both hashes.
  } finally {
    bitmap?.close();
    if (canvas) canvas.width = canvas.height = 0;
  }
  return {file};
}

export function verifyOriginal(file: File, digest: string, original: NonNullable<PendingUpload["original"]>) {
  if (original.sha256 !== digest || original.byteSize !== file.size || original.fileName !== file.name) {
    throw new Error("请选择上次上传的同一张原图。");
  }
}

// Request streaming needs HTTP/2 or HTTP/3. Count bytes consumed by the
// browser, not server acknowledgement. Never retry a POST as a fallback.
export async function uploadBody(path: string, form: FormData, progress?: (value: number) => void): Promise<RequestInit> {
  if (!progress || location.protocol !== "https:" || !globalThis.ReadableStream) return { body: form };
  try {
    const url = new URL(path, location.origin);
    const entry = performance.getEntriesByName(url.href, "resource").at(-1) as PerformanceResourceTiming | undefined;
    if (entry?.nextHopProtocol !== "h2" && entry?.nextHopProtocol !== "h3") return {body:form};
    let supported = false;
    const probe = new Request(url, {
      method: "POST", body: new ReadableStream(), get duplex() { supported = true; return "half"; },
    } as RequestInit);
    if (!supported || probe.headers.has("Content-Type")) return {body:form};
    const encoded = new Response(form);
    const type = encoded.headers.get("Content-Type");
    if (!type) return {body:form};
    const body = await encoded.blob();
    let sent = 0;
    return {
      headers: {"Content-Type": type}, duplex: "half",
      body: body.stream().pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
        transform(chunk, controller) {
          sent += chunk.byteLength;
          controller.enqueue(chunk);
          progress(Math.floor(sent * 100 / body.size));
        },
      })),
    } as RequestInit;
  } catch {
    return {body:form};
  }
}
