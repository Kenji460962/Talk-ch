import {
  AnimationClip, Object3D, PropertyBinding, Quaternion, Vector3,
  type KeyframeTrack,
} from 'three';
import type { GLTF } from 'three/addons/loaders/GLTFLoader.js';
import type { Controls } from './physics.js';

type Property = 'position' | 'quaternion' | 'scale';
interface Channel {
  node: Object3D;
  index: number;
  property: Property;
  track: KeyframeTrack;
}
interface Surface {
  node: Object3D;
  base: Quaternion;
  delta: Quaternion;
  kind: 'pitch' | 'roll' | 'yaw';
  sign: number;
}

// Indices refer to the supplied, SHA-256-identified GLB. Other models need
// their own mapping. Only transforms are changed in memory.
const GEAR = new Set([3, 29, 36, 46, 54, 56, 58, 64, 66, 124, 126, 128, 130,
  138, 144, 154, 164, 166, 168, 170, 172]);
const SURFACES: Array<[number, number, 'pitch' | 'roll' | 'yaw', number]> = [
  [120, 22.29, 'pitch', 1], [150, 22.29, 'pitch', 1],
  [74, 19.58, 'roll', -1], [77, 22.29, 'roll', -1],
  [80, 22.29, 'roll', 1], [83, 19.58, 'roll', 1],
  [68, 22.29, 'yaw', 1], [71, 19.58, 'yaw', 1],
];
const START = 0.05;
const GEAR_END = 10.83;

function sample(channel: Channel, t: number): void {
  const { track, node, property } = channel;
  const times = track.times;
  let lo = 0, hi = times.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (times[mid] <= t) lo = mid;
    else hi = mid;
  }
  const amount = Math.max(0, Math.min(1, (t - times[lo]) / Math.max(1e-8, times[hi] - times[lo])));
  const values = track.values;
  if (property === 'quaternion') {
    const a = new Quaternion().fromArray(values, lo * 4);
    const b = new Quaternion().fromArray(values, hi * 4);
    node.quaternion.copy(a.slerp(b, amount));
  } else {
    const a = new Vector3().fromArray(values, lo * 3);
    const b = new Vector3().fromArray(values, hi * 3);
    node[property].copy(a.lerp(b, amount));
  }
}

export class AircraftRig {
  private constructor(private gearChannels: Channel[], private surfaces: Surface[]) {}

  static async create(gltf: GLTF): Promise<AircraftRig> {
    const clip: AnimationClip | undefined = gltf.animations[0];
    if (!clip) return new AircraftRig([], []);
    const ids = new Map<string, number>();
    const nodes = new Map<number, Object3D>();
    const jsonNodes: unknown[] = gltf.parser.json.nodes ?? [];
    for (let i = 0; i < jsonNodes.length; i++) {
      const node: Object3D = await gltf.parser.getDependency('node', i);
      nodes.set(i, node);
      ids.set(node.uuid, i);
      if (node.name) ids.set(node.name, i);
    }
    const channels: Channel[] = [];
    for (const track of clip.tracks) {
      const binding = PropertyBinding.parseTrackName(track.name);
      const index = ids.get(binding.nodeName ?? '');
      const property = binding.propertyName as string;
      if (index === undefined || !['position', 'quaternion', 'scale'].includes(property)) continue;
      channels.push({ node: nodes.get(index)!, index, property: property as Property, track });
    }
    // Start from the clip's first pose, including non-controlled transforms.
    for (const channel of channels) sample(channel, START);
    gltf.scene.updateMatrixWorld(true);
    const surfaces: Surface[] = [];
    for (const [index, peak, kind, sign] of SURFACES) {
      const ch = channels.find(c => c.index === index && c.property === 'quaternion');
      if (!ch) continue;
      const base = ch.node.quaternion.clone();
      const world = ch.node.getWorldQuaternion(new Quaternion());
      sample(ch, peak);
      const delta = base.clone().invert().multiply(ch.node.quaternion).normalize();
      if (delta.w < 0) delta.set(-delta.x, -delta.y, -delta.z, -delta.w);
      const axis = new Vector3(delta.x, delta.y, delta.z).applyQuaternion(world);
      const desired = kind === 'yaw' ? new Vector3(0, -1, 0) :
        new Vector3(kind === 'pitch' ? -1 : 1, 0, 0);
      if (axis.dot(desired) < 0) delta.invert();
      ch.node.quaternion.copy(base);
      surfaces.push({ node: ch.node, base, delta, kind, sign });
    }
    // The clip also moves a detached accessory. Keep it hidden in flight.
    const accessory = nodes.get(88);
    if (accessory) accessory.visible = false;
    return new AircraftRig(channels.filter(c => GEAR.has(c.index)), surfaces);
  }

  update(gearAmount: number, controls: Controls): void {
    const t = START + (GEAR_END - START) * gearAmount;
    for (const channel of this.gearChannels) sample(channel, t);
    for (const surface of this.surfaces) {
      const value = Math.max(-1, Math.min(1, controls[surface.kind] * surface.sign));
      const delta = value < 0 ? surface.delta.clone().invert() : surface.delta;
      surface.node.quaternion.copy(surface.base).multiply(new Quaternion().slerp(delta, Math.abs(value)));
    }
  }
}
