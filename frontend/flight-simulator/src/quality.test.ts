import { isQuality, QUALITY, readQuality, saveQuality } from './quality.js';

function assert(condition: boolean, message: string): void {
  if (!condition) throw new Error(message);
}
const values = new Map<string, string>();
const storage = {
  getItem: (key: string) => values.get(key) ?? null,
  setItem: (key: string, value: string) => { values.set(key, value); },
};
assert(readQuality(storage) === '1k', 'Balanced is the first-run default');
for (const quality of ['2k', '1k', '512'] as const) {
  saveQuality(quality, storage);
  assert(readQuality(storage) === quality, 'Quality preference persists');
}
values.forEach((_v, key) => values.set(key, 'invalid'));
assert(readQuality(storage) === '1k', 'Invalid preference falls back to balanced');
assert(!isQuality('auto') && !isQuality(null), 'Only supported qualities are accepted');
const blocked = {
  getItem: (): string | null => { throw new Error('Unavailable'); },
  setItem: (): void => { throw new Error('Unavailable'); },
};
assert(readQuality(blocked) === '1k', 'Unavailable storage does not block play');
saveQuality('2k', blocked);
assert(QUALITY['2k'].textureSize === 2048 && QUALITY['1k'].textureSize === 1024 &&
  QUALITY['512'].textureSize === 512, 'Texture sizes match the options');
assert(QUALITY['2k'].maxPixelRatio > QUALITY['1k'].maxPixelRatio &&
  QUALITY['1k'].maxPixelRatio > QUALITY['512'].maxPixelRatio, 'Resolution caps scale with quality');
console.log('Quality tests passed.');
