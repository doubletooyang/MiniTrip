/**
 * Lightweight native browser Canvas receipt compressor (~180–260 KB JPEG, max 1600px long edge)
 * + Web Share API helper so mobile users can send offline-queued receipts directly to their Personal Agent.
 */

const MAX_LONG_EDGE = 1600;
const JPEG_QUALITY = 0.82;
const SKIP_IF_SMALLER_BYTES = 220 * 1024;

export async function compressReceiptImage(file: File): Promise<File> {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return file;
  }
  if (!file.type || !file.type.startsWith("image/")) {
    return file;
  }
  if (
    file.size <= SKIP_IF_SMALLER_BYTES &&
    (file.type === "image/jpeg" || file.type === "image/webp")
  ) {
    return file;
  }

  let objectUrl: string | null = null;
  try {
    objectUrl = URL.createObjectURL(file);
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("image decode failed"));
      el.src = objectUrl!;
    });

    const origW = img.naturalWidth || img.width;
    const origH = img.naturalHeight || img.height;
    if (!origW || !origH) return file;

    const longEdge = Math.max(origW, origH);
    const scale = longEdge > MAX_LONG_EDGE ? MAX_LONG_EDGE / longEdge : 1;
    const targetW = Math.max(1, Math.round(origW * scale));
    const targetH = Math.max(1, Math.round(origH * scale));

    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (!ctx) return file;

    // White background so transparent PNG receipts stay legible in JPEG
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(0, 0, targetW, targetH);
    ctx.drawImage(img, 0, 0, targetW, targetH);

    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob((b) => resolve(b), "image/jpeg", JPEG_QUALITY)
    );
    if (!blob || (blob.size >= file.size && file.type === "image/jpeg")) {
      return file;
    }

    const baseName = (file.name || "receipt").replace(/\.[^.]+$/, "");
    return new File([blob], `${baseName}.jpg`, {
      type: "image/jpeg",
      lastModified: file.lastModified || Date.now(),
    });
  } catch {
    return file;
  } finally {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
  }
}

export async function shareReceiptFilesToAgent(
  receipts: Array<{ file_name: string; mime_type: string; blob: Blob }>,
  tripTitle: string,
  lang: "en" | "zh" = "en"
): Promise<"shared" | "downloaded" | "cancelled"> {
  if (receipts.length === 0) return "cancelled";

  const files = receipts.map(
    (r, idx) =>
      new File([r.blob], r.file_name || `receipt_${idx + 1}.jpg`, {
        type: r.mime_type || "image/jpeg",
      })
  );

  if (
    typeof navigator !== "undefined" &&
    typeof navigator.share === "function" &&
    typeof navigator.canShare === "function" &&
    navigator.canShare({ files })
  ) {
    try {
      await navigator.share({
        title: lang === "zh" ? `MiniTrip 离线小票 · ${tripTitle}` : `MiniTrip Offline Receipts · ${tripTitle}`,
        text:
          lang === "zh"
            ? `这是我在「${tripTitle}」离线期间拍的 ${files.length} 张小票，请帮我识别商户与原币种金额并记入 MiniTrip 账本。`
            : `Here are ${files.length} offline receipt photo(s) from "${tripTitle}". Please read the merchant, amount, and original currency and log them into my MiniTrip ledger.`,
        files,
      });
      return "shared";
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return "cancelled";
      }
      // Fall through to local download fallback
    }
  }

  for (const f of files) {
    const url = URL.createObjectURL(f);
    const a = document.createElement("a");
    a.href = url;
    a.download = f.name;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return "downloaded";
}
