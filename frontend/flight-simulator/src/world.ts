import * as THREE from 'three';
import type { Quality } from './quality.js';
import { terrainHeight } from './terrain.js';

const SUN = new THREE.Vector3(-0.55, 0.42, -0.72).normalize();

function seededRandom(seed: number): () => number {
  return () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 4294967296;
  };
}

export function createWorld(scene: THREE.Scene, quality: Quality): THREE.Mesh {
  scene.background = new THREE.Color(0xa9d5ee);
  scene.fog = new THREE.FogExp2(0xa9d5ee, 0.000038);
  const sky = new THREE.Mesh(
    new THREE.SphereGeometry(45000, 32, 16),
    new THREE.ShaderMaterial({
      side: THREE.BackSide, depthWrite: false,
      uniforms: {
        sun: { value: SUN }, zenith: { value: new THREE.Color(0x3779bb) },
        horizon: { value: new THREE.Color(0xb9dcef) },
      },
      vertexShader: `
        varying vec3 direction;
        void main() {
          direction = position;
          gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
        }`,
      fragmentShader: `
        uniform vec3 sun;
        uniform vec3 zenith;
        uniform vec3 horizon;
        varying vec3 direction;
        void main() {
          vec3 d = normalize(direction);
          vec3 col = mix(horizon, zenith, pow(max(d.y, 0.0), 0.65));
          float s = max(dot(d, sun), 0.0);
          col += vec3(1.0, 0.72, 0.38) * (0.18 * pow(s, 40.0) + 1.5 * smoothstep(0.9995, 0.9998, s));
          gl_FragColor = vec4(col, 1.0);
          #include <tonemapping_fragment>
          #include <colorspace_fragment>
        }`,
    }),
  );
  sky.frustumCulled = false;
  scene.add(sky);
  scene.add(new THREE.HemisphereLight(0xe3f2ff, 0x8c9583, 2.1));
  const sun = new THREE.DirectionalLight(0xfff0d9, 2.4);
  sun.position.copy(SUN).multiplyScalar(1000);
  scene.add(sun);

  const segments = quality === '2k' ? 220 : quality === '1k' ? 160 : 112;
  const landGeometry = new THREE.PlaneGeometry(70000, 70000, segments, segments);
  landGeometry.rotateX(-Math.PI / 2);
  const landVertices = landGeometry.getAttribute('position');
  for (let i = 0; i < landVertices.count; i++) {
    landVertices.setY(i, terrainHeight(landVertices.getX(i), landVertices.getZ(i)) - 0.02);
  }
  landGeometry.computeVertexNormals();
  const land = new THREE.Mesh(landGeometry, new THREE.ShaderMaterial({
    uniforms: {
      sun: { value: SUN }, haze: { value: new THREE.Color(0xb9dcef) },
      detail: { value: quality === '2k' ? 2 : quality === '1k' ? 1 : 0 },
      grass: { value: new THREE.Color(0x778852) },
      forest: { value: new THREE.Color(0x314c32) },
      rock: { value: new THREE.Color(0x9b9585) },
      water: { value: new THREE.Color(0x387888) },
    },
    vertexShader: `
      varying vec3 world;
      varying vec3 slopeNormal;
      void main() {
        world = (modelMatrix * vec4(position, 1.0)).xyz;
        slopeNormal = normal;
        gl_Position = projectionMatrix * viewMatrix * vec4(world, 1.0);
      }`,
    fragmentShader: `
      uniform vec3 sun, haze, grass, forest, rock, water;
      uniform float detail;
      varying vec3 world;
      varying vec3 slopeNormal;
      float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
      float noise(vec2 p) {
        vec2 i = floor(p), f = fract(p);
        f = f*f*(3.0-2.0*f);
        return mix(mix(hash(i),hash(i+vec2(1,0)),f.x),
          mix(hash(i+vec2(0,1)),hash(i+vec2(1,1)),f.x),f.y);
      }
      void main() {
        vec2 p = world.xz;
        float dist = distance(cameraPosition, world);
        vec3 n = normalize(slopeNormal);
        float broad = noise(p * 0.00019 + 13.0);
        vec2 warp = vec2(noise(p*0.00042), noise(p*0.00042+8.0)) - 0.5;
        float patches = noise(p*0.0011 + warp*2.5);
        float trees = smoothstep(0.40, 0.70, patches*0.55 + broad*0.45);
        vec3 col = mix(grass, forest, trees);
        float steep = 1.0 - max(n.y, 0.0);
        col = mix(col, rock, smoothstep(0.025, 0.16, steep) * 0.8);
        col = mix(col, vec3(0.78,0.81,0.79), smoothstep(1650.0, 2200.0, world.y)*0.7);
        // Irregular coastlines and a winding river in the lowlands.
        float away = smoothstep(3800.0, 6500.0, length(p));
        float sea = away * (1.0-smoothstep(0.28,0.32,broad + world.y/1800.0));
        float riverX = p.x - (2200.0 + 1800.0*sin(p.y*0.00032) + 500.0*sin(p.y*0.0009));
        float river = away * (1.0-smoothstep(85.0,120.0,abs(riverX))) *
          (1.0-smoothstep(100.0,250.0,world.y));
        float wet = max(sea, river);
        float nearDetail = 1.0-smoothstep(800.0, 4000.0, dist);
        // Broken field boundaries and canopy variation follow world coordinates.
        vec2 fieldUV = mat2(0.94,-0.34,0.34,0.94)*p / vec2(210.0,330.0) + warp;
        float field = hash(floor(fieldUV));
        float fieldMask = (1.0-trees)*(1.0-smoothstep(3000.0,9000.0,dist));
        col *= 1.0 + (field-0.5)*0.22*fieldMask;
        float canopy = noise(p*0.026 + warp*2.0);
        col *= 1.0 + (canopy-0.5)*0.42*trees*nearDetail;
        if (detail > 0.0) {
          col *= 1.0 + (noise(p*0.018)-0.5)*0.23*nearDetail;
        }
        if (detail > 1.0) {
          col *= 1.0 + (noise(p*0.075)-0.5)*0.12*(1.0-smoothstep(100.0,800.0,dist));
        }
        float diffuse = 0.52 + 0.58*max(dot(n,sun),0.0);
        col *= diffuse;
        vec3 viewDir = normalize(cameraPosition-world);
        float fresnel = pow(1.0-max(viewDir.y,0.0), 3.0);
        float ripple = noise(p*0.035 + warp*3.0);
        vec3 waterCol = mix(water*(0.85+0.18*ripple), haze*0.75, fresnel*0.65);
        waterCol += vec3(1.0,0.85,0.62)*pow(max(dot(reflect(-sun,n),viewDir),0.0),90.0)*0.4;
        col = mix(col, waterCol, wet);
        float fog = 1.0-exp(-dist*0.000027);
        col = mix(col, haze, fog);
        gl_FragColor = vec4(col, 1.0);
        #include <tonemapping_fragment>
        #include <colorspace_fragment>
      }`,
  }));
  scene.add(land);

  const box = (w: number, h: number, d: number, color: number, x: number, y: number, z: number) => {
    const obj = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), new THREE.MeshStandardMaterial({ color, roughness: 0.95 }));
    obj.position.set(x, y, z);
    scene.add(obj);
    return obj;
  };
  box(95, 0.08, 3400, 0x444b54, 0, 0.04, -300);
  const markings: Array<[number, number, number, number]> = [];
  for (let z = -1930; z < 1330; z += 65) markings.push([0, z, 1.5, 28]);
  for (let z = -1950; z < 1350; z += 40) {
    markings.push([-43, z, 1.2, 39], [43, z, 1.2, 39]);
  }
  for (const z of [-1870, 1270]) {
    for (let x = -35; x <= 35; x += 7) {
      if (x !== 0) markings.push([x, z, 3, 50]);
    }
  }
  const marks = new THREE.InstancedMesh(
    new THREE.BoxGeometry(1, 0.015, 1),
    new THREE.MeshStandardMaterial({ color: 0xe8e7d9, roughness: 1 }), markings.length,
  );
  const dummy = new THREE.Object3D();
  markings.forEach(([x, z, w, d], i) => {
    dummy.position.set(x, 0.091, z);
    dummy.scale.set(w, 1, d);
    dummy.updateMatrix();
    marks.setMatrixAt(i, dummy.matrix);
  });
  scene.add(marks);
  box(140, 0.06, 600, 0x5c6267, 165, 0.03, -200);
  box(120, 0.06, 32, 0x5c6267, 85, 0.03, -200);
  for (let i = 0; i < 3; i++) {
    box(55, 16, 75, 0x78838a, 220, 8, -380 + 130 * i);
    box(59, 1.4, 79, 0x495661, 220, 16.4, -380 + 130 * i);
  }

  const random = seededRandom(71);
  // Small instanced groves and settlements give the airfield a sense of scale.
  const treeCount = quality === '2k' ? 3600 : quality === '1k' ? 1800 : 600;
  const trees = new THREE.InstancedMesh(
    new THREE.IcosahedronGeometry(1, 0),
    new THREE.MeshStandardMaterial({ color: 0x496642, roughness: 1, flatShading: true }), treeCount,
  );
  for (let i = 0; i < treeCount; i++) {
    const grove = Math.floor(i / (treeCount / 30));
    const angle = grove * 2.39996;
    const radius = 1700 + (grove % 6) * 850;
    dummy.position.set(Math.cos(angle) * radius + (random() - 0.5) * 230,
      0, Math.sin(angle) * radius + (random() - 0.5) * 230);
    dummy.position.y = terrainHeight(dummy.position.x, dummy.position.z) + 4;
    dummy.rotation.set(0, random() * 6.28, 0);
    dummy.scale.set(3 + random() * 3, 5 + random() * 5, 3 + random() * 3);
    dummy.updateMatrix();
    trees.setMatrixAt(i, dummy.matrix);
  }
  scene.add(trees);
  const houses = new THREE.InstancedMesh(
    new THREE.BoxGeometry(1, 1, 1),
    new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 1 }), 150,
  );
  for (let i = 0; i < 150; i++) {
    const village = Math.floor(i / 25), a = village * 1.0472 + 0.35;
    const h = 4 + random() * 7;
    dummy.position.set(Math.cos(a) * 3800 + (i % 5 - 2) * 24,
      h / 2, Math.sin(a) * 3800 + (Math.floor(i / 5) % 5 - 2) * 27);
    dummy.position.y += terrainHeight(dummy.position.x, dummy.position.z);
    dummy.rotation.set(0, 0, 0);
    dummy.scale.set(12 + random() * 5, h, 13 + random() * 7);
    dummy.updateMatrix();
    houses.setMatrixAt(i, dummy.matrix);
    houses.setColorAt(i, new THREE.Color([0xa99a81, 0xc2b7a4, 0x9d9f98][i % 3]));
  }
  scene.add(houses);
  const cloudCount = quality === '2k' ? 120 : quality === '1k' ? 75 : 35;
  const clouds = new THREE.InstancedMesh(
    new THREE.IcosahedronGeometry(1, quality === '2k' ? 2 : 1),
    new THREE.ShaderMaterial({
      transparent: true, depthWrite: false,
      uniforms: { sun: { value: SUN }, haze: { value: new THREE.Color(0xb9dcef) } },
      vertexShader: `
        varying vec3 world, norm;
        varying float seed;
        void main() {
          vec4 p = modelMatrix * instanceMatrix * vec4(position, 1.0);
          world = p.xyz;
          // Instance scaling is nonuniform. Transform normals with its inverse scale.
          mat3 m = mat3(instanceMatrix);
          vec3 invScale = vec3(dot(m[0],m[0]),dot(m[1],m[1]),dot(m[2],m[2]));
          norm = normalize(mat3(modelMatrix) * m * (normal / invScale));
          seed = dot(instanceMatrix[3].xz,vec2(0.0013,0.0007));
          gl_Position = projectionMatrix * viewMatrix * p;
        }`,
      fragmentShader: `
        uniform vec3 sun, haze;
        varying vec3 world, norm;
        varying float seed;
        void main() {
          vec3 n = normalize(norm);
          vec3 eye = normalize(cameraPosition-world);
          float edge = smoothstep(0.0,0.48,max(dot(n,eye),0.0));
          float wisps = 0.92 + 0.08*sin(world.x*0.012 + sin(world.z*0.009) + seed);
          float lit = 0.62 + 0.38*max(dot(n,sun),0.0);
          vec3 col = mix(vec3(0.56,0.65,0.72),vec3(1.0,0.98,0.91),lit);
          float fog = 1.0-exp(-distance(cameraPosition,world)*0.000027);
          gl_FragColor = vec4(mix(col,haze,fog), 0.78*edge*wisps);
          #include <tonemapping_fragment>
          #include <colorspace_fragment>
        }`,
    }), cloudCount,
  );
  for (let i = 0; i < cloudCount; i++) {
    const cluster = Math.floor(i / 5);
    const x = Math.sin(cluster * 2.4) * (5000 + (cluster % 4) * 2600);
    const z = Math.cos(cluster * 2.4) * (5000 + (cluster % 4) * 2600);
    dummy.position.set(x + (random() - 0.5) * 780, 1700 + (cluster % 5) * 410 + random() * 150, z + (random() - 0.5) * 600);
    dummy.rotation.set(0, random() * 6.28, 0);
    dummy.scale.set(160 + random() * 300, 75 + random() * 115, 150 + random() * 220);
    dummy.updateMatrix();
    clouds.setMatrixAt(i, dummy.matrix);
  }
  scene.add(clouds);
  return sky;
}

export function createExhaust(parent: THREE.Object3D): (throttle: number, time: number) => void {
  const jets: THREE.Group[] = [];
  for (const x of [-1.05, 1.05]) {
    const jet = new THREE.Group();
    jet.position.set(x, 0.05, 8.7);
    parent.add(jet);
    const layers: Array<[number, number, number, number]> = [
      [0.55, 1, 5.5, 0x54aaff], [0.23, 0.6, 4.1, 0xd4f3ff],
    ];
    for (const [radius, , length, color] of layers) {
      const cone = new THREE.Mesh(
        new THREE.ConeGeometry(radius, length, 12, 1, true),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.6, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide }),
      );
      cone.rotation.x = Math.PI / 2;
      cone.position.z = length / 2;
      jet.add(cone);
    }
    jets.push(jet);
  }
  return (throttle, time) => {
    const boost = Math.max(0, (throttle - 0.85) / 0.15);
    for (const jet of jets) {
      jet.visible = throttle > 0.05;
      jet.scale.set(0.55 + throttle * 0.45, 0.55 + throttle * 0.45,
        (0.16 + throttle * 0.55 + boost * 1.5) * (1 + 0.04 * Math.sin(time * 37)));
      jet.children.forEach((child, i) => {
        const mat = (child as THREE.Mesh<THREE.BufferGeometry, THREE.MeshBasicMaterial>).material;
        mat.color.set(i ? 0xd4f3ff : 0x54aaff).lerp(new THREE.Color(i ? 0xffe0a0 : 0xff7024), boost);
        mat.opacity = (i ? 0.72 : 0.42) * throttle;
      });
    }
  };
}

/** Dispose shared resources once, including textures embedded in the model. */
export function disposeScene(root: THREE.Object3D): void {
  const geometries = new Set<THREE.BufferGeometry>();
  const materials = new Set<THREE.Material>();
  const textures = new Set<THREE.Texture>();
  root.traverse((o) => {
    if (o instanceof THREE.Mesh || o instanceof THREE.Line || o instanceof THREE.Points) {
      if (o.geometry) geometries.add(o.geometry);
      const list = Array.isArray(o.material) ? o.material : [o.material];
      list.forEach(m => materials.add(m));
    }
  });
  materials.forEach(m => {
    for (const value of Object.values(m)) if (value instanceof THREE.Texture) textures.add(value);
  });
  textures.forEach(t => {
    const image = t.image;
    t.dispose();
    if (typeof ImageBitmap !== 'undefined' && image instanceof ImageBitmap) image.close();
  });
  materials.forEach(m => m.dispose());
  geometries.forEach(g => g.dispose());
}
