export const MAX_IMAGE_BYTES = 5 * 1024 * 1024

export const isSupportedImageDataUrl = (value: string) =>
  /^data:image\/(?:jpeg|png|webp);base64,(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(
    value,
  ) && value.includes(',') && value.length > value.indexOf(',') + 1

export const thumbnailDimensions = (
  width: number,
  height: number,
  maxEdge = 2000,
) => {
  const scale = Math.min(1, maxEdge / Math.max(width, height))
  return { width: Math.round(width * scale), height: Math.round(height * scale) }
}
