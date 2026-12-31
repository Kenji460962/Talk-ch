import { createFlight, liftCoefficient, stepFlight, toggleGear, type Controls } from './physics.js';

function assert(condition: boolean, message: string): void {
  if (!condition) throw new Error(message);
}
const neutral: Controls = { pitch: 0, roll: 0, yaw: 0, throttle: 0.65 };
const dt = 1 / 120;

const airborne = createFlight();
toggleGear(airborne);
assert(airborne.gear, 'Gear deploys in flight');
toggleGear(airborne);
assert(!airborne.gear, 'Gear retracts in flight');

const ground = createFlight(true);
toggleGear(ground);
assert(ground.gear, 'Gear cannot retract on the ground');
for (let i = 0; i < 120; i++) stepFlight(ground, { ...neutral, throttle: 0 }, dt);
assert(ground.status === 'grounded' && ground.position.y === 2, 'Ground contact remains stable');
for (let i = 0; i < 120 * 25 && ground.status === 'grounded'; i++) {
  stepFlight(ground, { ...neutral, throttle: 1, pitch: i > 120 * 5 ? 0.7 : 0 }, dt);
}
assert(ground.status === 'airborne', 'Runway start permits takeoff');

const pitched = createFlight();
const rolled = createFlight();
const yawed = createFlight();
for (let i = 0; i < 30; i++) {
  stepFlight(pitched, { ...neutral, pitch: 1 }, dt);
  stepFlight(rolled, { ...neutral, roll: 1 }, dt);
  stepFlight(yawed, { ...neutral, yaw: 1 }, dt);
}
assert(pitched.attitude.x > 0, 'Positive pitch raises the nose');
assert(rolled.attitude.z < 0, 'Positive roll banks right');
assert(yawed.attitude.y < 0, 'Positive yaw turns right');
assert(liftCoefficient(0.8) < liftCoefficient(0.3), 'Lift falls beyond stall');

const a = createFlight(), b = createFlight();
for (let i = 0; i < 120 * 30; i++) {
  stepFlight(a, neutral, dt);
  stepFlight(b, neutral, dt);
}
assert(a.position.distanceTo(b.position) < 1e-8, 'Fixed-step simulation is deterministic');
assert(Number.isFinite(a.position.length()) && a.velocity.length() <= 450.001, 'Simulation stays finite');

const impact = createFlight();
impact.position.y = 2.1;
impact.velocity.y = -20;
impact.gear = true;
stepFlight(impact, neutral, dt);
assert(impact.status === 'crashed', 'Hard landing ends the flight');
console.log('Flight physics tests passed.');
