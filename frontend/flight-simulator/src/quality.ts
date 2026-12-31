export type Quality = '2k' | '1k' | '512';

export interface QualitySettings {
  textureSize: number;
  maxPixelRatio: number;
  initialScale: number;
  antialias: boolean;
}

export const QUALITY: Record<Quality, QualitySettings> = {
  '2k': { textureSize: 2048, maxPixelRatio: 1.75, initialScale: 1, antialias: true },
  '1k': { textureSize: 1024, maxPixelRatio: 1.25, initialScale: 0.9, antialias: true },
  '512': { textureSize: 512, maxPixelRatio: 1, initialScale: 0.8, antialias: false },
};

const STORAGE_KEY = 'talk-ch.flight.quality.v1';
type QualityStorage = Pick<Storage, 'getItem' | 'setItem'>;

export function isQuality(value: unknown): value is Quality {
  return value === '2k' || value === '1k' || value === '512';
}

export function readQuality(storage?: QualityStorage): Quality {
  try {
    const value = (storage ?? window.localStorage).getItem(STORAGE_KEY);
    return isQuality(value) ? value : '1k';
  } catch {
    return '1k';
  }
}

export function saveQuality(quality: Quality, storage?: QualityStorage): void {
  try {
    (storage ?? window.localStorage).setItem(STORAGE_KEY, quality);
  } catch {
    // Private browsing or disabled storage must not prevent play.
  }
}
