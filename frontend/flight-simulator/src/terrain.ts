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
    // Ridged detail follows the larger mountain masses.
    const ridges = 1 - Math.abs(2 * noise(x * 0.0012 + 4, z * 0.0012 - 3) - 1);
    const crags = noise(x * 0.0024 - 8, z * 0.0024 + 5);
    height += envelope * Math.min(1, height / 700) * (135 * (ridges - 0.55) + 55 * (crags - 0.5));
  }
  // Keep the airfield level while adding low rolling ground elsewhere.
  height += smooth(3500, 6500, distance) * (1 - smooth(29000, 34500, distance)) *
    (7 + 16 * noise(x * 0.0011, z * 0.0011));
  const foothills = smooth(4500, 8500, distance) * (1 - smooth(16000, 22000, distance));
  if (foothills > 0) {
    const folds = 1 - Math.abs(2 * noise(x * 0.00055 + 21, z * 0.00055 - 9) - 1);
    height += foothills * 290 * folds * folds * noise(x * 0.00023, z * 0.00023 + 11);
  }
  // A wide glacial trough with a gently undulating floor and branching valleys.
  const valleyAxis = -11000 + 1600 * Math.sin(z * 0.00022) + 450 * Math.sin(z * 0.00061);
  const valleySpan = smooth(-26000, -21000, z) * (1 - smooth(17000, 23000, z));
  const valleyWidth = 1600 + 500 * Math.cos(z * 0.00027);
  const valleyOffset = Math.abs(x - valleyAxis);
  const trough = (1 - smooth(valleyWidth * 0.32, valleyWidth * 1.8, valleyOffset)) * valleySpan;
  if (trough > 0) {
    const floor = 18 + 18 * noise(x * 0.0008 + 2, z * 0.0008);
    height = height * (1 - trough) + floor * trough;
    // Exposed ribs and broken rock on the valley walls.
    const wall = 4 * trough * (1 - trough);
    height += wall * (95 * (1 - Math.abs(2 * noise(x * 0.002, z * 0.0015) - 1)) - 45);
    const brookX = valleyAxis + 180 * Math.sin(z * 0.0011);
    const brookWidth = 330 + 90 * Math.cos(z * 0.0008);
    const bed = (1 - smooth(brookWidth * 0.55, brookWidth * 1.5, Math.abs(x - brookX))) * trough;
    height = height * (1 - bed) - 12 * bed;
  }
  for (const [junction, side] of [[-13000, 1], [2500, -1], [11000, 1]]) {
    const along = (z - junction) * side;
    if (along <= -1200 || along >= 7200) continue;
    const branchAxis = -11000 + 1600 * Math.sin(z * 0.00022) +
      side * Math.max(0, along) * 0.72 + 300 * Math.sin(z * 0.0007);
    const branch = (1 - smooth(250, 1150, Math.abs(x - branchAxis))) *
      smooth(-1200, 400, along) * (1 - smooth(4300, 7200, along));
    height = height * (1 - 0.72 * branch) + 65 * branch * 0.72;
  }
  // Eroded tablelands with steep escarpments and broad, nearly level tops.
  const mesaRadius = Math.hypot((x + 17500) / 4800, (z - 9000) / 3900);
  if (mesaRadius < 1.25) {
    const rim = mesaRadius + (noise(x * 0.0009, z * 0.0009) - 0.5) * 0.17;
    const mesa = 1 - smooth(0.67, 1.12, rim);
    const cap = 1250 + 90 * noise(x * 0.0006 + 7, z * 0.0006);
    height = height * (1 - mesa) + cap * mesa;
  }
  // An old volcanic cone, with an eroded rim and a shallow summit basin.
  const coneRadius = Math.hypot((x - 3500) / 4700, (z - 17500) / 4300);
  if (coneRadius < 1) {
    const angle = Math.atan2(z - 17500, x - 3500);
    const roughRadius = coneRadius * (1 + 0.12 * Math.sin(3 * angle + 0.7) +
      0.06 * Math.sin(7 * angle)) + (noise(x * 0.001, z * 0.001) - 0.5) * 0.055;
    const cone = (1 - smooth(0.06, 1, roughRadius)) * 2100 * (1 - smooth(0.83, 1, coneRadius));
    const crater = (1 - smooth(0.05, 0.22, roughRadius)) * 820;
    height = Math.max(height, cone - crater);
  }
  // Sand seas alternate with exposed rocky ground and wind-shaped dunes.
  const desertRadius = Math.hypot((x + 18500) / 6700, (z + 15000) / 5200);
  if (desertRadius < 1.2) {
    const desert = 1 - smooth(0.72, 1.18, desertRadius);
    const bend = noise(x * 0.0007 + 9, z * 0.0007);
    const dunes = Math.pow(0.5 + 0.5 * Math.sin(x * 0.008 + z * 0.002 + bend * 9), 2.5);
    const desertHeight = 180 + 140 * noise(x * 0.0004, z * 0.0004) + 46 * dunes;
    height = height * (1 - desert) + desertHeight * desert;
  }
  // A broad valley narrows into a river and opens into an eastern bay.
  const riverZ = -6500 + 1700 * Math.sin(x * 0.00028) + 500 * Math.sin(x * 0.00071);
  const riverDistance = Math.abs(z - riverZ);
  const active = smooth(-30000, -25000, x) * (1 - smooth(18000, 22000, x));
  const valley = (1 - smooth(600, 2500 + 400 * Math.sin(x * 0.0004), riverDistance)) * active;
  height *= 1 - 0.85 * valley;
  const channel = (1 - smooth(200, 650, riverDistance)) * active;
  height = height * (1 - channel) - 18 * channel;
  const lakeRadius = Math.hypot((x + 9000) / 2400, (z - 4000) / 1700);
  const lake = 1 - smooth(0.65, 1.1, lakeRadius + 0.08 * noise(x * 0.001, z * 0.001));
  height = height * (1 - lake) - 30 * lake;
  const coast = 16000 + 2400 * Math.sin(z * 0.00024) + 800 * Math.sin(z * 0.00063);
  const sea = smooth(coast - 900, coast + 1200, x);
  return height * (1 - sea) - (60 + 45 * noise(x * 0.0002, z * 0.0002)) * sea;
}

/** Water is a flat surface at sea level for the existing flight collision code. */
export function terrainHeight(x: number, z: number): number {
  return Math.max(0, terrainElevation(x, z));
}
