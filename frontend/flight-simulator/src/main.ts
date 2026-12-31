import * as THREE from 'three';
import type { GLTF } from 'three/addons/loaders/GLTFLoader.js';
import { loadModel, TextureLoadError } from './model-loader.js';
import { AircraftRig } from './rig.js';
import { FlightInput } from './input.js';
import { BOOST_THRESHOLD, clamp, createFlight, stepFlight, toggleGear, type FlightState } from './physics.js';
import { createExhaust, createShadowTracker, createWorld, disposeScene, setWorldHour, updateEnvironment } from './world.js';
import { isHour, readHour, saveHour } from './environment-time.js';
import { terrainHeight } from './terrain.js';
import { isQuality, QUALITY, readQuality, saveQuality, type Quality } from './quality.js';

function element<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element: ${id}`);
  return el as T;
}

const root = element('flight-app');
const stage = element('flight-stage');
const menu = element('flight-menu');
const hud = element('flight-hud');
const pausePanel = element('flight-paused');
const loading = element('flight-loading');
const message = element('flight-message');
const startButton = element<HTMLButtonElement>('flight-start');
const qualityOptions = Array.from(document.querySelectorAll<HTMLInputElement>('input[name="flight-quality"]'));
const settingsPanel = element('flight-settings');
const settingsQuality = element<HTMLSelectElement>('flight-settings-quality');
const startHour = element<HTMLSelectElement>('flight-start-hour');
const settingsHour = element<HTMLSelectElement>('flight-settings-hour');
let selectedHour = readHour();
for (let hour = 0; hour < 24; hour++) {
  const label = String(hour).padStart(2, '0') + ':00';
  for (const select of [startHour, settingsHour]) select.add(new Option(label, String(hour)));
}
startHour.value = String(selectedHour);
const settingsDescription = element('flight-settings-description');
const discardButton = element<HTMLButtonElement>('flight-discard');
const location = element<HTMLSelectElement>('flight-location');
const slider = element<HTMLInputElement>('flight-throttle');
const gearButton = element<HTMLButtonElement>('flight-gear');
const cameraButton = element<HTMLButtonElement>('flight-camera');
const pauseButton = element<HTMLButtonElement>('flight-pause');
const resumeButton = element<HTMLButtonElement>('flight-resume');
const cancelButton = element<HTMLButtonElement>('flight-cancel');
const restartButton = element<HTMLButtonElement>('flight-restart');
const exitButton = element<HTMLButtonElement>('flight-exit');
const modelUrls: Record<Quality, string> = {
  '2k': root.getAttribute('data-model-2k')!,
  '1k': root.getAttribute('data-model-1k')!,
  '512': root.getAttribute('data-model-512')!,
};
const descriptions: Record<Quality, string> = {
  '2k': '細部が鮮明です。GPUとメモリの負荷が高くなります。',
  '1k': '画質と負荷のバランスを重視します。',
  '512': '細部を簡略化し、GPUとメモリの負荷を抑えます。',
};

interface FlightSnapshot {
  state: FlightState;
  gearAmount: number;
  throttle: number;
  free: boolean;
  orbitAz: number;
  orbitEl: number;
  orbitDistance: number;
  cameraPosition: THREE.Vector3;
}

let session: FlightSession | null = null;
let loadingController: AbortController | null = null;
let generation = 0;
let selectedQuality: Quality = readQuality();
let pendingFlight: FlightSnapshot | null = null;

function syncQuality(): void {
  qualityOptions.forEach(option => { option.checked = option.value === selectedQuality; });
}
syncQuality();
qualityOptions.forEach(option => option.addEventListener('change', () => {
  if (option.checked && isQuality(option.value)) selectedQuality = option.value;
}));

function showMenu(text = ''): void {
  menu.hidden = false;
  hud.hidden = true;
  pausePanel.hidden = true;
  pausePanel.inert = false;
  settingsPanel.hidden = true;
  loading.hidden = true;
  startButton.disabled = false;
  startButton.textContent = pendingFlight ? '飛行を再読み込み' : 'ゲーム開始';
  discardButton.hidden = !pendingFlight;
  syncQuality();
  startHour.value = String(selectedHour);
  message.textContent = text;
}

function textureLimit(scene: THREE.Object3D, maxSize: number, signal: AbortSignal): Promise<void> {
  if (maxSize >= 2048) return Promise.resolve();
  const textures = new Set<THREE.Texture>();
  scene.traverse(o => {
    if (!(o instanceof THREE.Mesh)) return;
    for (const mat of Array.isArray(o.material) ? o.material : [o.material]) {
      for (const v of Object.values(mat)) if (v instanceof THREE.Texture) textures.add(v);
    }
  });
  const images = new Map<CanvasImageSource, THREE.Texture[]>();
  for (const texture of textures) {
    const image = texture.image as CanvasImageSource | undefined;
    if (image) images.set(image, [...(images.get(image) ?? []), texture]);
  }
  return (async () => {
    for (const [image, list] of images) {
      if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
      const size = image as unknown as { width: number; height: number };
      const factor = Math.min(1, maxSize / Math.max(size.width, size.height));
      if (factor >= 1 || !size.width || !size.height) continue;
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(size.width * factor));
      canvas.height = Math.max(1, Math.round(size.height * factor));
      const ctx = canvas.getContext('2d');
      if (!ctx) continue;
      ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
      for (const texture of list) {
        texture.image = canvas;
        texture.needsUpdate = true;
      }
      if (typeof ImageBitmap !== 'undefined' && image instanceof ImageBitmap) image.close();
      // Yield between textures so cancellation and the loading screen remain responsive.
      await new Promise<void>(resolve => setTimeout(resolve, 0));
    }
  })();
}

class FlightSession {
  private scene = new THREE.Scene();
  private camera = new THREE.PerspectiveCamera(62, 1, 2, 100000);
  private aircraft = new THREE.Group();
  private renderer!: THREE.WebGLRenderer;
  private updateShadow!: (position: THREE.Vector3) => void;
  private canvas: HTMLCanvasElement | null = null;
  private context: WebGL2RenderingContext | null = null;
  private disposed = false;
  private input!: FlightInput;
  private sky: THREE.Mesh;
  private rig: AircraftRig;
  private exhaust: (throttle: number, time: number) => void;
  private state: FlightState;
  private lifetime = new AbortController();
  private observer!: ResizeObserver;
  private frame = 0;
  private last = 0;
  private accumulator = 0;
  private hudTime = 0;
  private gearAmount: number;
  private paused = false;
  private free = false;
  private cameraReady = false;
  private orbitAz = 0;
  private orbitEl = 0.25;
  private orbitDistance = 24;
  private pixelBase = 1;
  private renderScale = 1;
  private frameAverage = 1 / 60;
  private adaptTime = 0;
  private drag: { id: number; x: number; y: number } | null = null;
  private scratch = new THREE.Vector3();
  private look = new THREE.Vector3();

  constructor(gltf: GLTF, rig: AircraftRig, runway: boolean, qualityLevel: Quality, restore?: FlightSnapshot) {
    let modelAttached = false;
    try {
      this.rig = rig;
      this.state = restore?.state ?? createFlight(runway);
      this.gearAmount = restore?.gearAmount ?? (runway ? 1 : 0);
      if (restore) {
        this.free = restore.free;
        this.orbitAz = restore.orbitAz;
        this.orbitEl = restore.orbitEl;
        this.orbitDistance = restore.orbitDistance;
        this.camera.position.copy(restore.cameraPosition);
        this.cameraReady = true;
      }
      const quality = QUALITY[qualityLevel];
      // Own the canvas and context before constructing the renderer, which can
      // itself throw after acquiring a context.
      this.canvas = document.createElement('canvas');
      this.context = this.canvas.getContext('webgl2', {
        antialias: quality.antialias, alpha: false, powerPreference: 'high-performance',
      });
      if (!this.context) throw new Error('WebGL 2 initialization failed');
      this.renderer = new THREE.WebGLRenderer({
        canvas: this.canvas, context: this.context,
        antialias: quality.antialias, alpha: false, powerPreference: 'high-performance',
      });
      this.renderer.outputColorSpace = THREE.SRGBColorSpace;
      this.renderer.shadowMap.enabled = true;
      this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
      this.pixelBase = Math.min(devicePixelRatio || 1, quality.maxPixelRatio);
      this.renderScale = quality.initialScale;
      this.renderer.setPixelRatio(this.pixelBase * this.renderScale);
      this.renderer.domElement.className = 'flight-canvas';
      stage.prepend(this.renderer.domElement);
      this.sky = createWorld(this.scene, qualityLevel, selectedHour);
      this.updateShadow = createShadowTracker(this.scene, qualityLevel);
      gltf.scene.traverse(object => {
        if (object instanceof THREE.Mesh) object.castShadow = true;
      });
      const model = new THREE.Group();
      model.rotation.y = Math.PI;
      model.scale.setScalar(7.2);
      gltf.scene.position.y -= 0.1;
      model.add(gltf.scene);
      this.aircraft.add(model);
      this.scene.add(this.aircraft);
      modelAttached = true;
      this.exhaust = createExhaust(this.aircraft);
      this.input = new FlightInput(slider, element('flight-stick'), element('flight-yaw-stick'), code => {
        if (code === 'KeyG') this.gear();
        if (code === 'KeyC') this.cameraMode();
        if (code === 'KeyP') this.setPaused(!this.paused);
      }, restore?.throttle);
      const signal = this.lifetime.signal;
      const canvas = this.renderer.domElement;
      canvas.addEventListener('pointerdown', e => {
        if (!this.free || this.drag) return;
        this.drag = { id: e.pointerId, x: e.clientX, y: e.clientY };
        canvas.setPointerCapture(e.pointerId);
        e.preventDefault();
      }, { signal });
      canvas.addEventListener('pointermove', e => {
        if (!this.drag || this.drag.id !== e.pointerId) return;
        this.orbitAz -= (e.clientX - this.drag.x) * 0.006;
        this.orbitEl = clamp(this.orbitEl + (e.clientY - this.drag.y) * 0.006, -1.1, 1.4);
        this.drag.x = e.clientX; this.drag.y = e.clientY;
      }, { signal });
      const endDrag = (e: PointerEvent) => { if (this.drag?.id === e.pointerId) this.drag = null; };
      canvas.addEventListener('pointerup', endDrag, { signal });
      canvas.addEventListener('pointercancel', endDrag, { signal });
      canvas.addEventListener('lostpointercapture', endDrag, { signal });
      canvas.addEventListener('wheel', e => {
        if (!this.free) return;
        this.orbitDistance = clamp(this.orbitDistance * Math.exp(e.deltaY * 0.001), 12, 180);
        e.preventDefault();
      }, { passive: false, signal });
      canvas.addEventListener('webglcontextlost', e => {
        e.preventDefault();
        this.setPaused(true);
        element('flight-pause-text').textContent = '描画コンテキストが失われました。再開始または終了してください。';
        resumeButton.disabled = true;
      }, { signal });
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) this.setPaused(true);
      }, { signal });
      this.observer = new ResizeObserver(() => this.resize());
      this.observer.observe(stage);
      this.resize();
      this.frame = requestAnimationFrame(this.tick);
    } catch (error) {
      this.dispose();
      if (!modelAttached) disposeScene(gltf.scene);
      throw error;
    }
  }

  private resize(): void {
    const w = Math.max(1, stage.clientWidth), h = Math.max(1, stage.clientHeight);
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  private tick = (now: number): void => {
    if (this.paused) return;
    const rawDt = this.last ? (now - this.last) / 1000 : 0;
    const dt = Math.min(rawDt, 0.2);
    this.last = now;
    if (rawDt > 0 && rawDt < 1) {
      this.frameAverage += (rawDt - this.frameAverage) * 0.08;
      this.adaptTime += rawDt;
      if (this.adaptTime > 1.5) {
        const next = clamp(this.renderScale + (this.frameAverage > 0.045 ? -0.1 :
          this.frameAverage < 0.019 ? 0.05 : 0), 0.55, 1);
        if (Math.abs(next - this.renderScale) > 0.001) {
          this.renderScale = next;
          this.renderer.setPixelRatio(this.pixelBase * next);
          this.resize();
        }
        this.adaptTime = 0;
      }
    }
    const controls = this.input.read(dt);
    this.accumulator += dt;
    const fixed = 1 / 120;
    while (this.accumulator >= fixed) {
      stepFlight(this.state, controls, fixed);
      this.accumulator -= fixed;
    }
    const goal = this.state.gear ? 1 : 0;
    this.gearAmount += clamp(goal - this.gearAmount, -dt * 0.65, dt * 0.65);
    this.rig.update(this.gearAmount, controls);
    this.aircraft.position.copy(this.state.position);
    this.aircraft.quaternion.copy(this.state.attitude);
    this.exhaust(controls.throttle, this.state.elapsed);
    this.updateCamera(dt);
    this.sky.position.copy(this.camera.position);
    updateEnvironment(this.sky, this.state.elapsed);
    this.updateShadow(this.state.position);
    this.renderer.render(this.scene, this.camera);
    this.hudTime += dt;
    if (this.hudTime > 0.1) {
      this.updateHud(controls.throttle);
      this.hudTime = 0;
    }
    if (this.state.status === 'crashed') {
      this.setPaused(true);
      element('flight-pause-text').textContent = '着地時に機体が損傷しました。再開始できます。';
      resumeButton.disabled = true;
      return;
    }
    this.frame = requestAnimationFrame(this.tick);
  };

  private updateCamera(dt: number): void {
    if (this.free) {
      const r = this.orbitDistance, el = this.orbitEl;
      this.camera.position.copy(this.state.position).add(new THREE.Vector3(
        Math.sin(this.orbitAz) * Math.cos(el) * r,
        Math.sin(el) * r,
        Math.cos(this.orbitAz) * Math.cos(el) * r,
      ));
      this.camera.position.y = Math.max(terrainHeight(this.camera.position.x, this.camera.position.z) + 1.5, this.camera.position.y);
      this.camera.up.set(0, 1, 0);
      this.camera.lookAt(this.state.position);
      return;
    }
    const desired = new THREE.Vector3(0, 3.6, 15).applyQuaternion(this.state.attitude).add(this.state.position);
    desired.y = Math.max(terrainHeight(desired.x, desired.z) + 1.5, desired.y);
    if (!this.cameraReady) { this.camera.position.copy(desired); this.cameraReady = true; }
    else this.camera.position.lerp(desired, 1 - Math.exp(-7 * dt));
    this.look.set(0, 0.2, -5).applyQuaternion(this.state.attitude).add(this.state.position);
    this.camera.up.set(0, 1, 0).lerp(this.scratch.set(0, 1, 0).applyQuaternion(this.state.attitude), 0.38).normalize();
    this.camera.lookAt(this.look);
  }

  private updateHud(throttle: number): void {
    const s = this.state;
    element('flight-speed').textContent = String(Math.round(s.airspeed * 1.94384));
    element('flight-altitude').textContent = String(Math.round(Math.max(0, s.position.y) * 3.28084));
    element('flight-vspeed').textContent = `${s.verticalSpeed >= 0 ? '+' : ''}${Math.round(s.verticalSpeed * 196.85)}`;
    const forward = this.scratch.set(0, 0, -1).applyQuaternion(s.attitude);
    const heading = (Math.atan2(forward.x, -forward.z) * 180 / Math.PI + 360) % 360;
    element('flight-heading').textContent = String(Math.round(heading) % 360).padStart(3, '0');
    element('flight-aoa').textContent = (s.angleOfAttack * 180 / Math.PI).toFixed(1);
    element('flight-power').textContent = `${Math.round(throttle * 100)}%${throttle > BOOST_THRESHOLD ? ' AB' : ''}`;
    element('flight-status').textContent = s.status === 'grounded' ? '地上' : '飛行中';
    gearButton.textContent = s.gear ? '脚 展開' : '脚 格納';
    gearButton.disabled = s.status === 'grounded';
  }

  gear(): void { if (!this.paused) toggleGear(this.state); stage.focus({ preventScroll: true }); }
  snapshot(): FlightSnapshot {
    const s = this.state;
    return {
      state: { ...s, position: s.position.clone(), velocity: s.velocity.clone(),
        attitude: s.attitude.clone(), rates: s.rates.clone() },
      gearAmount: this.gearAmount, throttle: this.input.throttle, free: this.free,
      orbitAz: this.orbitAz, orbitEl: this.orbitEl, orbitDistance: this.orbitDistance,
      cameraPosition: this.camera.position.clone(),
    };
  }
  /** Draw one frame after a quality change without advancing the simulation. */
  renderPaused(): void {
    this.aircraft.position.copy(this.state.position);
    this.aircraft.quaternion.copy(this.state.attitude);
    const controls = this.input.read(0);
    this.rig.update(this.gearAmount, controls);
    this.exhaust(controls.throttle, this.state.elapsed);
    this.updateCamera(0);
    this.sky.position.copy(this.camera.position);
    updateEnvironment(this.sky, this.state.elapsed);
    this.updateShadow(this.state.position);
    this.renderer.render(this.scene, this.camera);
    this.updateHud(controls.throttle);
  }

  setHour(hour: number): void {
    setWorldHour(this.sky, hour);
    this.renderPaused();
  }
  cameraMode(): void {
    if (this.paused) return;
    this.free = !this.free;
    if (this.free) {
      const p = this.camera.position.clone().sub(this.state.position);
      this.orbitDistance = clamp(p.length(), 12, 180);
      this.orbitAz = Math.atan2(p.x, p.z);
      this.orbitEl = Math.asin(clamp(p.y / this.orbitDistance, -1, 1));
    }
    cameraButton.textContent = this.free ? '視点 自由' : '視点 追従';
    stage.focus({ preventScroll: true });
  }
  setPaused(value: boolean): void {
    if (value === this.paused) return;
    this.paused = value;
    pausePanel.hidden = !value;
    if (value) {
      cancelAnimationFrame(this.frame);
      this.input.clear();
      element('flight-pause-text').textContent = '飛行を一時停止しています。';
      resumeButton.disabled = false;
      resumeButton.focus({ preventScroll: true });
    } else {
      this.last = 0;
      this.accumulator = 0;
      stage.focus({ preventScroll: true });
      this.frame = requestAnimationFrame(this.tick);
    }
  }
  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    // Cleanup must continue even if initialization stopped partway through.
    const release = (fn: () => void) => { try { fn(); } catch { /* continue releasing */ } };
    release(() => cancelAnimationFrame(this.frame));
    release(() => this.lifetime.abort());
    release(() => this.observer?.disconnect());
    release(() => this.input?.dispose());
    release(() => disposeScene(this.scene));
    release(() => this.renderer?.dispose());
    release(() => this.context?.getExtension('WEBGL_lose_context')?.loseContext());
    release(() => this.canvas?.remove());
    this.context = null;
    this.canvas = null;
  }
}

function stop(): void {
  generation++;
  loadingController?.abort();
  loadingController = null;
  session?.dispose();
  session = null;
}

async function start(): Promise<void> {
  stop();
  const id = generation;
  const level = selectedQuality;
  const restore = pendingFlight ?? undefined;
  const modelUrl = modelUrls[level];
  const maxTexture = QUALITY[level].textureSize;
  const controller = new AbortController();
  loadingController = controller;
  menu.hidden = true;
  pausePanel.hidden = true;
  pausePanel.inert = false;
  settingsPanel.hidden = true;
  hud.hidden = true;
  loading.hidden = false;
  message.textContent = '';
  let model: GLTF | null = null;
  try {
    const response = await fetch(modelUrl, { signal: controller.signal });
    if (!response.ok) throw new Error('Model fetch failed');
    const bytes = await response.arrayBuffer();
    model = await loadModel(bytes, new URL('.', new URL(modelUrl, window.location.href)).href,
      maxTexture, controller.signal);
    if (controller.signal.aborted) throw new DOMException('Cancelled', 'AbortError');
    const rig = await AircraftRig.create(model);
    await textureLimit(model.scene, maxTexture, controller.signal);
    if (controller.signal.aborted || id !== generation) throw new DOMException('Cancelled', 'AbortError');
    hud.hidden = false;
    loading.hidden = true;
    cameraButton.textContent = '視点 追従';
    // The constructor owns the model, including when initialization fails.
    const ownedModel = model;
    model = null;
    session = new FlightSession(ownedModel, rig, location.value === 'runway', level, restore);
    loadingController = null;
    pendingFlight = null;
    saveQuality(level);
    cameraButton.textContent = restore?.free ? '視点 自由' : '視点 追従';
    if (restore) {
      session.setPaused(true);
      session.renderPaused();
      element('flight-pause-text').textContent = restore.state.status === 'crashed' ?
        '着地時に機体が損傷しました。再開始できます。' : '画質を変更しました。再開できます。';
      resumeButton.disabled = restore.state.status === 'crashed';
    } else {
      stage.focus({ preventScroll: true });
    }
  } catch (error) {
    if (model) disposeScene(model.scene);
    if (id !== generation) return;
    session?.dispose();
    session = null;
    loadingController = null;
    showMenu(controller.signal.aborted ? '読み込みをキャンセルしました。' :
      error instanceof TextureLoadError ? 'テクスチャを読み込めませんでした。再試行してください。' :
      pendingFlight ? '機体を読み込めませんでした。飛行状態を保持しています。再試行できます。' :
        '機体を読み込めませんでした。通信状態とWebGL対応を確認し、再試行してください。');
  }
}

function closeSettings(): void {
  settingsPanel.hidden = true;
  pausePanel.inert = false;
  element('flight-open-settings').focus({ preventScroll: true });
}

startButton.addEventListener('click', () => {
  const hour = Number(startHour.value);
  if (isHour(hour)) { selectedHour = hour; saveHour(hour); }
  void start();
});
cancelButton.addEventListener('click', () => {
  stop();
  showMenu(pendingFlight ? '読み込みをキャンセルしました。飛行状態を保持しています。' : '読み込みをキャンセルしました。');
});
gearButton.addEventListener('click', () => session?.gear());
cameraButton.addEventListener('click', () => session?.cameraMode());
pauseButton.addEventListener('click', () => session?.setPaused(true));
resumeButton.addEventListener('click', () => session?.setPaused(false));
restartButton.addEventListener('click', () => { pendingFlight = null; void start(); });
exitButton.addEventListener('click', () => {
  stop(); pendingFlight = null; showMenu('飛行を終了しました。'); startButton.focus();
});
discardButton.addEventListener('click', () => {
  pendingFlight = null; showMenu('保持中の飛行を終了しました。'); startButton.focus();
});
element('flight-open-settings').addEventListener('click', () => {
  if (!session) return;
  settingsQuality.value = selectedQuality;
  settingsHour.value = String(selectedHour);
  settingsDescription.textContent = descriptions[selectedQuality];
  pausePanel.inert = true;
  settingsPanel.hidden = false;
  settingsQuality.focus({ preventScroll: true });
});
settingsQuality.addEventListener('change', () => {
  if (isQuality(settingsQuality.value)) settingsDescription.textContent = descriptions[settingsQuality.value];
});
element('flight-close-settings').addEventListener('click', closeSettings);
settingsPanel.addEventListener('keydown', e => { if (e.key === 'Escape') closeSettings(); });
element('flight-apply-quality').addEventListener('click', () => {
  const next = settingsQuality.value;
  if (!session || !isQuality(next)) return;
  const hour = Number(settingsHour.value);
  if (!isHour(hour)) return;
  const hourChanged = hour !== selectedHour;
  selectedHour = hour;
  saveHour(hour);
  if (next === selectedQuality) {
    if (hourChanged) session.setHour(hour);
    closeSettings();
    return;
  }
  pendingFlight = session.snapshot();
  selectedQuality = next;
  syncQuality();
  void start();
});
window.addEventListener('pagehide', () => { stop(); pendingFlight = null; showMenu(); });
