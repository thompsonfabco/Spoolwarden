// Spoolwarden shared components, the media addition (the design, components 1.5, 7.8):
// pages that show photos or a pairing code. Exports qrImage and sets globalThis.SW_MEDIA.
import { h } from "./components.js";

// the QR block's image (7.8): the Hub's SVG through a Blob URL
export function qrImage(svgText, alt) {
  const url = URL.createObjectURL(new Blob([svgText], { type: "image/svg+xml" }));
  const img = h("img", { class: "qr__image", alt, width: 224, height: 224, src: url });
  const revoke = () => URL.revokeObjectURL(url);
  img.addEventListener("load", revoke, { once: true });
  img.addEventListener("error", revoke, { once: true });
  return img;
}

export const SW_MEDIA = Object.freeze({ qrImage });
globalThis.SW_MEDIA = SW_MEDIA;
export default SW_MEDIA;
