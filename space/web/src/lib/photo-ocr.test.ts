import { test } from 'node:test'
import assert from 'node:assert/strict'
import { isSupportedImageDataUrl, thumbnailDimensions } from './photo-ocr.ts'

test('image data URL accepts supported base64 image types only', () => {
  assert.equal(isSupportedImageDataUrl('data:image/jpeg;base64,/9j/'), true)
  assert.equal(isSupportedImageDataUrl('data:image/png;base64,iVBORw=='), true)
  assert.equal(isSupportedImageDataUrl('data:image/webp;base64,UklGRg=='), true)
  assert.equal(isSupportedImageDataUrl('data:image/gif;base64,R0lG'), false)
  assert.equal(isSupportedImageDataUrl('data:image/png;base64,not-base64!'), false)
  assert.equal(isSupportedImageDataUrl('https://example.com/image.png'), false)
})

test('thumbnail dimensions keep aspect ratio and cap the longest edge', () => {
  assert.deepEqual(thumbnailDimensions(4000, 2000), { width: 2000, height: 1000 })
  assert.deepEqual(thumbnailDimensions(1000, 1500), { width: 1000, height: 1500 })
})
