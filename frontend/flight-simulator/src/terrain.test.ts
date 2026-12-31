import { terrainElevation, terrainHeight } from './terrain.js';

function assert(condition: boolean, message: string): void {
  if (!condition) throw new Error(message);
}
assert(terrainHeight(0, 0) === 0, 'Airfield remains level');
assert(terrainElevation(0, -6500) < 0, 'River bed is below water level');
assert(terrainElevation(30000, 0) < 0, 'Eastern coast opens into the sea');
assert(terrainHeight(30000, 0) === 0, 'Water collision surface is at sea level');
for (let x = -20000; x < 25000; x += 317) {
  for (let z = -18000; z < 18000; z += 439) {
    const h = terrainHeight(x, z);
    assert(Number.isFinite(h) && h >= 0, 'Collision heights are finite and nonnegative');
    assert(Math.abs(h - terrainHeight(x + 1, z)) < 20, 'Terrain changes continuously');
  }
}
console.log('Terrain tests passed.');
