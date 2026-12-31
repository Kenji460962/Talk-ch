const smooth = (a: number, b: number, x: number) => {
  const t = Math.max(0, Math.min(1, (x - a) / (b - a)));
  return t * t * (3 - 2 * t);
};

function hash(x: number, z: number): number {
  const n = Math.sin(x * 127.1 + z * 311.7) * 43758.5453;
  return n - Math.floor(n);
}

function noise(x: number, z: number): number {
  const ix = Math.floor(x), iz = Math.floor(z);
  const fx = smooth(0, 1, x - ix), fz = smooth(0, 1, z - iz);
  const a = hash(ix, iz) * (1 - fx) + hash(ix + 1, iz) * fx;
  const b = hash(ix, iz + 1) * (1 - fx) + hash(ix + 1, iz + 1) * fx;
  return a * (1 - fz) + b * fz;
}

/** Flat airfield region with procedurally generated distant hills, in metres. */
export function terrainHeight(x: number, z: number): number {
  const distance = Math.hypot(x, z);
  const envelope = smooth(8000, 13500, distance) * (1 - smooth(29000, 34500, distance));
  if (!envelope) return 0;
  const broad = noise(x * 0.00017 + 12, z * 0.00017 - 8);
  const detail = noise(x * 0.00048 - 4, z * 0.00048 + 7);
  const ridge = 1 - Math.abs(2 * noise(x * 0.00029, z * 0.00029) - 1);
  return envelope * Math.max(0, (broad * 0.63 + detail * 0.16 + ridge * 0.21 - 0.23) * 3000);
}
