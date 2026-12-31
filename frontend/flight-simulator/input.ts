import { clamp, type Controls } from './physics.js';

const KEYS = new Set(['KeyW', 'KeyS', 'KeyA', 'KeyD', 'KeyQ', 'KeyE',
  'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'ShiftLeft', 'ShiftRight',
  'ControlLeft', 'ControlRight', 'KeyG', 'KeyC', 'KeyP']);

export class FlightInput {
  private keys = new Set<string>();
  private sticks = { flight: { x: 0, y: 0 }, yaw: { x: 0, y: 0 } };
  private axes = { pitch: 0, roll: 0, yaw: 0 };
  private controller = new AbortController();
  throttle = 0.65;

  constructor(
    private slider: HTMLInputElement,
    flightStick: HTMLElement,
    yawStick: HTMLElement,
    command: (code: string) => void,
    initialThrottle = 0.65,
  ) {
    const signal = this.controller.signal;
    this.throttle = clamp(initialThrottle, 0, 1);
    slider.value = String(this.throttle);
    slider.addEventListener('input', () => { this.throttle = Number(slider.value); }, { signal });
    slider.addEventListener('pointerup', () => {
      slider.blur();
      document.getElementById('flight-stage')?.focus({ preventScroll: true });
    }, { signal });
    window.addEventListener('keydown', e => {
      if (!KEYS.has(e.code)) return;
      if (e.target instanceof HTMLElement &&
        ['INPUT', 'SELECT', 'BUTTON', 'TEXTAREA'].includes(e.target.tagName) &&
        !(e.code === 'KeyP' && e.target.id === 'flight-resume')) return;
      e.preventDefault();
      if (!e.repeat && ['KeyG', 'KeyC', 'KeyP'].includes(e.code)) command(e.code);
      this.keys.add(e.code);
    }, { signal });
    window.addEventListener('keyup', e => { this.keys.delete(e.code); }, { signal });
    window.addEventListener('blur', () => this.clear(), { signal });
    this.bindStick(flightStick, 'flight', signal);
    this.bindStick(yawStick, 'yaw', signal);
  }

  private bindStick(el: HTMLElement, key: 'flight' | 'yaw', signal: AbortSignal): void {
    let active: number | null = null;
    const knob = el.querySelector<HTMLElement>('.stick-knob')!;
    const move = (e: PointerEvent) => {
      const r = el.getBoundingClientRect();
      const radius = Math.max(1, Math.min(r.width, r.height) * 0.34);
      let x = (e.clientX - r.left - r.width / 2) / radius;
      let y = (e.clientY - r.top - r.height / 2) / radius;
      const length = Math.hypot(x, y);
      if (length > 1) { x /= length; y /= length; }
      this.sticks[key] = { x, y };
      knob.style.transform = `translate(${x * radius}px, ${y * radius}px)`;
    };
    el.addEventListener('pointerdown', e => {
      if (active !== null) return;
      active = e.pointerId;
      el.setPointerCapture(e.pointerId);
      move(e);
      e.preventDefault();
    }, { signal });
    el.addEventListener('pointermove', e => { if (active === e.pointerId) move(e); }, { signal });
    const end = (e: PointerEvent) => {
      if (active !== e.pointerId) return;
      active = null;
      this.sticks[key] = { x: 0, y: 0 };
      knob.style.transform = '';
    };
    el.addEventListener('pointerup', end, { signal });
    el.addEventListener('pointercancel', end, { signal });
    el.addEventListener('lostpointercapture', end, { signal });
  }

  read(dt: number): Controls {
    const has = (...codes: string[]) => codes.some(c => this.keys.has(c)) ? 1 : 0;
    const pitch = has('KeyS', 'ArrowDown') - has('KeyW', 'ArrowUp') - this.sticks.flight.y;
    const roll = has('KeyD', 'ArrowRight') - has('KeyA', 'ArrowLeft') + this.sticks.flight.x;
    const yaw = has('KeyE') - has('KeyQ') + this.sticks.yaw.x;
    const adjust = has('ShiftLeft', 'ShiftRight') - has('ControlLeft', 'ControlRight');
    this.throttle = clamp(this.throttle + adjust * dt * 0.35, 0, 1);
    this.slider.value = String(this.throttle);
    const a = 1 - Math.exp(-12 * dt);
    this.axes.pitch += (clamp(pitch, -1, 1) - this.axes.pitch) * a;
    this.axes.roll += (clamp(roll, -1, 1) - this.axes.roll) * a;
    this.axes.yaw += (clamp(yaw, -1, 1) - this.axes.yaw) * a;
    return { ...this.axes, throttle: this.throttle };
  }

  clear(): void {
    this.keys.clear();
    this.sticks = { flight: { x: 0, y: 0 }, yaw: { x: 0, y: 0 } };
    this.axes = { pitch: 0, roll: 0, yaw: 0 };
    document.querySelectorAll<HTMLElement>('.stick-knob').forEach(el => { el.style.transform = ''; });
  }

  dispose(): void { this.clear(); this.controller.abort(); }
}
