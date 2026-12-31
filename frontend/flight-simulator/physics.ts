import { Euler, Quaternion, Vector3 } from 'three';
import { terrainHeight } from './terrain.js';

export interface Controls {
  pitch: number;
  roll: number;
  yaw: number;
  throttle: number;
}

export type FlightStatus = 'airborne' | 'grounded' | 'crashed';

export interface FlightState {
  position: Vector3;
  velocity: Vector3;
  attitude: Quaternion;
  rates: Vector3;
  gear: boolean;
  status: FlightStatus;
  airspeed: number;
  angleOfAttack: number;
  verticalSpeed: number;
  elapsed: number;
}

export const clamp = (x: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, x));
export const BOOST_THRESHOLD = 0.85;
const UP = new Vector3(0, 1, 0);
const FORWARD = new Vector3(0, 0, -1);
const RIGHT = new Vector3(1, 0, 0);
// Generic game tuning in SI units. These values do not model a specific aircraft.
const MASS = 12000;
const WING_AREA = 58;
const GRAVITY = 9.81;

export function createFlight(runway = false): FlightState {
  return {
    position: new Vector3(0, runway ? 2 : 850, runway ? 800 : 350),
    velocity: new Vector3(0, 0, runway ? 0 : -115),
    attitude: new Quaternion().setFromEuler(new Euler(runway ? 0 : 0.023, 0, 0)),
    rates: new Vector3(),
    gear: runway,
    status: runway ? 'grounded' : 'airborne',
    airspeed: runway ? 0 : 115,
    angleOfAttack: 0,
    verticalSpeed: 0,
    elapsed: 0,
  };
}

export function toggleGear(s: FlightState): void {
  if (s.status !== 'grounded' && s.status !== 'crashed') s.gear = !s.gear;
}

export function liftCoefficient(alpha: number): number {
  const linear = clamp(0.18 + 4.2 * alpha, -1.35, 1.55);
  const stall = clamp((Math.abs(alpha) - 0.28) / 0.55, 0, 1);
  return linear * (1 - 0.72 * stall);
}

/** One fixed simulation step. The caller owns the timestep accumulator. */
export function stepFlight(s: FlightState, input: Controls, dt: number): void {
  if (s.status === 'crashed' || dt <= 0 || dt > 0.05) return;
  const pitch = clamp(input.pitch, -1, 1);
  const roll = clamp(input.roll, -1, 1);
  const yaw = clamp(input.yaw, -1, 1);
  const throttle = clamp(input.throttle, 0, 1);
  const speed = s.velocity.length();
  const effectiveness = clamp(speed / 95, s.status === 'grounded' ? 0.06 : 0.14, 1.35);
  const target = new Vector3(pitch * 0.72, -yaw * 0.35, -roll * 1.35).multiplyScalar(effectiveness);
  const response = 1 - Math.exp(-5 * dt);
  s.rates.lerp(target, response);
  const spin = s.rates.length();
  if (spin > 1e-7) {
    const dq = new Quaternion().setFromAxisAngle(s.rates.clone().divideScalar(spin), spin * dt);
    s.attitude.multiply(dq).normalize();
  }
  if (s.status === 'grounded') {
    const f = FORWARD.clone().applyQuaternion(s.attitude);
    const heading = Math.atan2(f.x, -f.z);
    const nose = clamp(Math.asin(clamp(f.y, -1, 1)), -0.025, speed > 55 ? 0.22 : 0.04);
    // The wheels constrain bank and pitch while the aircraft is on the ground.
    s.attitude.setFromEuler(new Euler(nose, -heading, 0, 'YXZ'));
    s.rates.z = 0;
  }
  const forward = FORWARD.clone().applyQuaternion(s.attitude);
  const up = UP.clone().applyQuaternion(s.attitude);
  const right = RIGHT.clone().applyQuaternion(s.attitude);
  const inverse = s.attitude.clone().invert();
  const localVelocity = s.velocity.clone().applyQuaternion(inverse);
  const alpha = speed > 1 ? Math.atan2(-localVelocity.y, -localVelocity.z) : 0;
  const density = 1.225 * Math.exp(-Math.max(0, s.position.y) / 8500);
  const q = 0.5 * density * speed * speed;
  const cl = liftCoefficient(alpha);
  const cd = 0.026 + 0.055 * cl * cl + (s.gear ? 0.055 : 0);
  const boost = clamp((throttle - BOOST_THRESHOLD) / (1 - BOOST_THRESHOLD), 0, 1);
  const thrust = (throttle * 105000 + boost * 65000) * clamp(density / 1.225, 0.25, 1);
  const force = forward.clone().multiplyScalar(thrust);
  force.y -= MASS * GRAVITY;
  if (speed > 1) {
    const direction = s.velocity.clone().divideScalar(speed);
    const liftDir = up.clone().addScaledVector(direction, -up.dot(direction)).normalize();
    force.addScaledVector(liftDir, q * WING_AREA * cl);
    force.addScaledVector(direction, -q * WING_AREA * cd);
    // Side slip is damped in the aircraft's lateral direction.
    force.addScaledVector(right, -localVelocity.x * Math.abs(localVelocity.x) * density * 18);
  }
  if (s.status === 'grounded') {
    const horizontal = s.velocity.clone().setY(0);
    if (horizontal.lengthSq() > 0.01) {
      force.addScaledVector(horizontal.normalize(), -MASS * GRAVITY * 0.025);
    }
  }
  s.velocity.addScaledVector(force, dt / MASS);
  // Bound numerical excursions when the tab resumes or the aircraft stalls.
  if (s.velocity.lengthSq() > 450 * 450) s.velocity.setLength(450);
  s.position.addScaledVector(s.velocity, dt);
  const floor = terrainHeight(s.position.x, s.position.z) + (s.gear ? 2 : 0.8);
  if (s.position.y <= floor) {
    const bank = Math.abs(right.y);
    if (s.status === 'airborne' && (!s.gear || s.velocity.y < -7 || bank > 0.38)) {
      s.status = 'crashed';
      s.position.y = floor;
      s.velocity.set(0, 0, 0);
      s.rates.set(0, 0, 0);
    } else {
      s.position.y = floor;
      s.velocity.y = Math.max(0, s.velocity.y);
      s.status = 'grounded';
    }
  } else if (s.status === 'grounded' && s.position.y > floor + 0.08) {
    s.status = 'airborne';
  }
  s.airspeed = s.velocity.length();
  s.angleOfAttack = alpha;
  s.verticalSpeed = s.velocity.y;
  s.elapsed += dt;
}
