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

/** Signed elevation for the rendered coast and river bed, in metres. */
export function terrainElevation(x: number, z: number): number {
  const distance = Math.hypot(x, z);
  const envelope = smooth(8000, 13500, distance) * (1 - smooth(29000, 34500, distance));
  let height = 0;
  if (envelope) {
    const broad = noise(x * 0.00017 + 12, z * 0.00017 - 8);
    const detail = noise(x * 0.00048 - 4, z * 0.00048 + 7);
    const ridge = 1 - Math.abs(2 * noise(x * 0.00029, z * 0.00029) - 1);
    height = envelope * Math.max(0, (broad * 0.63 + detail * 0.16 + ridge * 0.21 - 0.23) * 3000);
  }
  // A broad valley narrows into a river and opens into an eastern bay.
  const riverZ = -6500 + 1700 * Math.sin(x * 0.00028) + 500 * Math.sin(x * 0.00071);
  const riverDistance = Math.abs(z - riverZ);
  const active = smooth(-30000, -25000, x) * (1 - smooth(18000, 22000, x));
  const valley = (1 - smooth(600, 2500 + 400 * Math.sin(x * 0.0004), riverDistance)) * active;
  height *= 1 - 0.85 * valley;
  const channel = (1 - smooth(200, 650, riverDistance)) * active;
  height = height * (1 - channel) - 18 * channel;
  const coast = 16000 + 2400 * Math.sin(z * 0.00024) + 800 * Math.sin(z * 0.00063);
  const sea = smooth(coast - 900, coast + 1200, x);
  return height * (1 - sea) - (60 + 45 * noise(x * 0.0002, z * 0.0002)) * sea;
}

/** Water is a flat surface at sea level for the existing flight collision code. */
export function terrainHeight(x: number, z: number): number {
  return Math.max(0, terrainElevation(x, z));
}
