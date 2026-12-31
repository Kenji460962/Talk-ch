import { ImageBitmapLoader, type LoadingManager } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';

/**
 * Decode at reduced size for low-memory devices. GLTFLoader supplies blob URLs
 * for the images embedded in the provided GLB. Limit concurrent decodes so
 * the full-size images do not all have to remain in memory at once.
 */
class LimitedBitmapLoader extends ImageBitmapLoader {
  private queue: Promise<void> = Promise.resolve();
  constructor(manager: LoadingManager, private maxSize: number, private signal: AbortSignal) {
    super(manager);
  }

  override load(
    url: string,
    onLoad?: (data: ImageBitmap) => void,
    _onProgress?: (event: ProgressEvent) => void,
    onError?: (err: unknown) => void,
  ): void {
    this.manager.itemStart(url);
    const task = async () => {
      if (this.signal.aborted) throw new DOMException('Cancelled', 'AbortError');
      const response = await fetch(url, { signal: this.signal });
      const blob = await response.blob();
      // PNG dimensions are available in the header without decoding pixels.
      const header = new DataView(await blob.slice(0, 24).arrayBuffer());
      const png = header.byteLength >= 24 && header.getUint32(0) === 0x89504e47;
      const width = png ? header.getUint32(16) : 0;
      const height = png ? header.getUint32(20) : 0;
      let bitmap: ImageBitmap;
      if (width > this.maxSize || height > this.maxSize) {
        const scale = this.maxSize / Math.max(width, height);
        try {
          bitmap = await createImageBitmap(blob, {
            resizeWidth: Math.max(1, Math.round(width * scale)),
            resizeHeight: Math.max(1, Math.round(height * scale)),
            resizeQuality: 'high', premultiplyAlpha: 'none',
          });
        } catch {
          bitmap = await createImageBitmap(blob, { premultiplyAlpha: 'none' });
        }
      } else {
        bitmap = await createImageBitmap(blob, { premultiplyAlpha: 'none' });
        if (Math.max(bitmap.width, bitmap.height) > this.maxSize) {
          const scale = this.maxSize / Math.max(bitmap.width, bitmap.height);
          const smaller = await createImageBitmap(bitmap, {
            resizeWidth: Math.max(1, Math.round(bitmap.width * scale)),
            resizeHeight: Math.max(1, Math.round(bitmap.height * scale)), resizeQuality: 'high',
          });
          bitmap.close();
          bitmap = smaller;
        }
      }
      if (this.signal.aborted) { bitmap.close(); throw new DOMException('Cancelled', 'AbortError'); }
      onLoad?.(bitmap);
    };
    this.queue = this.queue.then(task).catch(error => {
      this.manager.itemError(url);
      onError?.(error);
    }).finally(() => this.manager.itemEnd(url));
  }
}

export function createModelLoader(maxSize: number, signal: AbortSignal): GLTFLoader {
  const loader = new GLTFLoader();
  if (typeof createImageBitmap !== 'undefined') {
    loader.register(parser => ({
      name: 'TALK_CH_limited_images',
      beforeRoot() {
        // GLTFLoader's typed parser exposes its image loader. The pinned
        // Three.js version is checked by the browser smoke test.
        if (parser.textureLoader instanceof ImageBitmapLoader) {
          parser.textureLoader = new LimitedBitmapLoader(parser.options.manager, maxSize, signal);
        }
        return null;
      },
    }));
  }
  return loader;
}
