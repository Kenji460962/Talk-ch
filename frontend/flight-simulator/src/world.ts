import * as THREE from 'three';
import type { Quality } from './quality.js';
import { terrainElevation, terrainHeight } from './terrain.js';

/** Stylized local solar path, with daylight from 06:00 to 18:00. */
function solarDirection(hour: number): THREE.Vector3 {
  const angle = (hour - 6) * Math.PI / 12;
  return new THREE.Vector3(Math.cos(angle)*0.95, Math.sin(angle)*0.9, -0.65).normalize();
}

// Shared height-dependent scattering approximation for the sky and terrain.
const ATMOSPHERE = `
  vec3 airColor(vec3 ray, vec3 sunDir, float altitude) {
    float high = smoothstep(0.0, 18000.0, max(altitude, 0.0));
    vec3 horizon = mix(vec3(0.48,0.68,0.83), vec3(0.26,0.45,0.68), high);
    vec3 zenith = mix(vec3(0.055,0.19,0.48), vec3(0.018,0.065,0.20), high);
    vec3 col = mix(horizon, zenith, pow(max(ray.y,0.0),0.65));
    float mu = max(dot(ray,sunDir),0.0);
    col += vec3(1.0,0.73,0.42)*(0.12*pow(mu,12.0)+0.3*pow(mu,96.0));
    float daylight = smoothstep(-0.14,0.12,sunDir.y);
    float twilight = (1.0-smoothstep(0.03,0.36,abs(sunDir.y))) *
      pow(max(dot(ray,normalize(vec3(sunDir.x,0.08,sunDir.z))),0.0),3.0);
    col = mix(col,vec3(0.95,0.38,0.16),twilight*0.55*daylight);
    return mix(vec3(0.008,0.015,0.045),col,daylight);
  }
  float airTransmission(vec3 eye, vec3 point, float quality) {
    float a = max(eye.y,0.0)/1800.0;
    float b = max(point.y,0.0)/1800.0;
    float delta = b-a;
    float meanDensity = quality < 0.5 ? exp(-(a+b)*0.5) :
      (abs(delta) < 0.001 ? exp(-a) : (exp(-a)-exp(-b))/delta);
    float opticalDepth = distance(eye,point)*(0.000010 + 0.000035*max(meanDensity,0.0));
    if (quality > 1.5) {
      float lowA = max(eye.y,0.0)/550.0;
      float lowB = max(point.y,0.0)/550.0;
      float lowDelta = lowB-lowA;
      float mist = abs(lowDelta)<0.001 ? exp(-lowA) : (exp(-lowA)-exp(-lowB))/lowDelta;
      opticalDepth += distance(eye,point)*0.000012*max(mist,0.0);
    }
    return exp(-opticalDepth);
  }
`;

function seededRandom(seed: number): () => number {
  return () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 4294967296;
  };
}

export function createWorld(scene: THREE.Scene, quality: Quality, hour = 12): THREE.Mesh {
  const solar = solarDirection(hour);
  const environmentTime = { value: 0 };
  scene.background = new THREE.Color(0xa9d5ee);
  scene.fog = new THREE.FogExp2(0xa9d5ee, 0.000038);
  const sky = new THREE.Mesh(
    new THREE.SphereGeometry(45000, 32, 16),
    new THREE.ShaderMaterial({
      side: THREE.BackSide, depthWrite: false,
      uniforms: {
        sun: { value: solar }, zenith: { value: new THREE.Color(0x3779bb) },
        horizon: { value: new THREE.Color(0xb9dcef) },
      },
      vertexShader: `
        varying vec3 direction;
        void main() {
          direction = position;
          gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
        }`,
      fragmentShader: `
        ${ATMOSPHERE}
        uniform vec3 sun;
        uniform vec3 zenith;
        uniform vec3 horizon;
        varying vec3 direction;
        void main() {
          vec3 d = normalize(direction);
          vec3 col = airColor(d, sun, cameraPosition.y);
          float s = max(dot(d, sun), 0.0);
          col += vec3(1.0, 0.72, 0.38) * smoothstep(0.0,0.04,sun.y) *
            (0.18 * pow(s, 40.0) + 1.5 * smoothstep(0.9995, 0.9998, s));
          gl_FragColor = vec4(col, 1.0);
          #include <tonemapping_fragment>
          #include <colorspace_fragment>
        }`,
    }),
  );
  sky.frustumCulled = false;
  sky.userData.environmentTime = environmentTime;
  scene.add(sky);
  const hemisphere = new THREE.HemisphereLight(0xe3f2ff, 0x8c9583, 2.1);
  scene.add(hemisphere);
  const sun = new THREE.DirectionalLight(0xfff0d9, 2.4);
  sun.name = 'world-sun';
  sun.position.copy(solar).multiplyScalar(1000);
  sun.castShadow = solar.y > 0.01;
  sun.userData.solar = solar;
  sun.intensity = 2.4 * THREE.MathUtils.smoothstep(solar.y, -0.04, 0.15);
  sun.color.lerp(new THREE.Color(0xff9b57), 1-THREE.MathUtils.smoothstep(solar.y, 0.05, 0.5));
  hemisphere.intensity = 0.3 + 1.8*THREE.MathUtils.smoothstep(solar.y,-0.12,0.2);
  const shadowSize = quality === '2k' ? 2048 : quality === '1k' ? 1024 : 512;
  sun.shadow.mapSize.set(shadowSize, shadowSize);
  sun.shadow.bias = -0.00004;
  sun.shadow.normalBias = 0.08;
  sun.shadow.radius = 2;
  scene.add(sun.target);
  scene.add(sun);

  const segments = quality === '2k' ? 320 : quality === '1k' ? 220 : 160;
  const landGeometry = new THREE.PlaneGeometry(70000, 70000, segments, segments);
  landGeometry.rotateX(-Math.PI / 2);
  const landVertices = landGeometry.getAttribute('position');
  const depths = new Float32Array(landVertices.count);
  const relief = new Float32Array(landVertices.count);
  for (let i = 0; i < landVertices.count; i++) {
    const h = terrainElevation(landVertices.getX(i), landVertices.getZ(i));
    landVertices.setY(i, Math.max(0, h));
    depths[i] = Math.max(0, -h);
  }
  const bakeRelief = () => {
    const sunXZ = new THREE.Vector2(solar.x, solar.z).normalize();
    const sunSlope = solar.y / Math.hypot(solar.x, solar.z);
    for (let i = 0; i < landVertices.count; i++) {
      const x = landVertices.getX(i), z = landVertices.getZ(i), h = landVertices.getY(i);
      let shadow = 0;
      if (solar.y > 0.01) {
        for (const d of [250, 750, 1800, 4000]) {
          const excess = terrainHeight(x + sunXZ.x*d, z + sunXZ.y*d) - h - d*sunSlope;
          shadow = Math.max(shadow, THREE.MathUtils.smoothstep(excess, -d*0.035, d*0.035));
        }
      }
      const basin = (terrainHeight(x+500,z)+terrainHeight(x-500,z)+terrainHeight(x,z+500)+terrainHeight(x,z-500))/4 - h;
      relief[i] = (1 - shadow*0.65) * (1 - 0.22*THREE.MathUtils.smoothstep(basin, 0, 130));
    }
    const attribute = landGeometry.getAttribute('relief');
    if (attribute) attribute.needsUpdate = true;
  };
  bakeRelief();
  sky.userData.setHour = (next: number) => {
    solar.copy(solarDirection(next));
    sun.castShadow = solar.y > 0.01;
    sun.intensity = 2.4 * THREE.MathUtils.smoothstep(solar.y, -0.04, 0.15);
    sun.color.set(0xfff0d9).lerp(new THREE.Color(0xff9b57), 1-THREE.MathUtils.smoothstep(solar.y, 0.05, 0.5));
    hemisphere.intensity = 0.3 + 1.8*THREE.MathUtils.smoothstep(solar.y,-0.12,0.2);
    bakeRelief();
  };
  landGeometry.setAttribute('waterDepth', new THREE.BufferAttribute(depths, 1));
  landGeometry.setAttribute('relief', new THREE.BufferAttribute(relief, 1));
  landGeometry.computeVertexNormals();
  const land = new THREE.Mesh(landGeometry, new THREE.ShaderMaterial({
    lights: true,
    uniforms: {
      ...THREE.UniformsUtils.clone(THREE.UniformsLib.lights),
      environmentTime,
      sun: { value: solar }, haze: { value: new THREE.Color(0xb9dcef) },
      detail: { value: quality === '2k' ? 2 : quality === '1k' ? 1 : 0 },
      grass: { value: new THREE.Color(0x778852) },
      forest: { value: new THREE.Color(0x314c32) },
      rock: { value: new THREE.Color(0x9b9585) },
      water: { value: new THREE.Color(0x387888) },
    },
    vertexShader: `
      #include <common>
      #include <shadowmap_pars_vertex>
      attribute float waterDepth, relief;
      varying float depthWater, terrainLight;
      varying vec3 world;
      varying vec3 slopeNormal;
      void main() {
        vec4 worldPosition = modelMatrix * vec4(position, 1.0);
        world = worldPosition.xyz;
        slopeNormal = normal;
        depthWater = waterDepth;
        terrainLight = relief;
        vec3 transformedNormal = normalMatrix * normal;
        #include <shadowmap_vertex>
        gl_Position = projectionMatrix * viewMatrix * worldPosition;
      }`,
    fragmentShader: `
      ${ATMOSPHERE}
      #include <common>
      #include <packing>
      #include <shadowmap_pars_fragment>
      const bool receiveShadow = true;
      #include <shadowmask_pars_fragment>
      varying float depthWater, terrainLight;
      uniform vec3 sun, haze, grass, forest, rock, water;
      uniform float detail, environmentTime;
      varying vec3 world;
      varying vec3 slopeNormal;
      float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
      float noise(vec2 p) {
        vec2 i = floor(p), f = fract(p);
        f = f*f*(3.0-2.0*f);
        return mix(mix(hash(i),hash(i+vec2(1,0)),f.x),
          mix(hash(i+vec2(0,1)),hash(i+vec2(1,1)),f.x),f.y);
      }
      vec2 waveSlope(vec2 p, vec2 direction, float frequency, float speed, float amplitude, float footprint) {
        vec2 across = vec2(-direction.y,direction.x);
        vec2 q = vec2(dot(p,direction),dot(p,across)*0.43)*frequency;
        q += vec2(environmentTime*speed*0.3,environmentTime*speed*0.08) + direction*19.0;
        float e = 0.14;
        float along = noise(q+vec2(e,0))-noise(q-vec2(e,0));
        float crosswise = noise(q+vec2(0,e))-noise(q-vec2(0,e));
        float band = 1.0-smoothstep(0.45,2.5,footprint*frequency);
        return (direction*along + across*crosswise*0.43)*(amplitude*band/e);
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
        float coast = 16000.0 + 2400.0*sin(p.y*0.00024) + 800.0*sin(p.y*0.00063);
        float coastal = smoothstep(coast-100.0,coast+180.0,p.x) * (1.0-smoothstep(0.0,35.0,world.y));
        float lakeR = length((p-vec2(-9000.0,4000.0))/vec2(2400.0,1700.0));
        float shoreNoise = noise(p*0.003 + 12.0)-0.5;
        float lakeShore = (1.0-smoothstep(0.84,0.91,lakeR+shoreNoise*0.05)) *
          (1.0-smoothstep(0.0,25.0,world.y));
        // Evaluate shorelines per fragment to avoid the coarse terrain grid
        // becoming visible at the water boundary.
        float riverZ = -6500.0 + 1700.0*sin(p.x*0.00028) + 500.0*sin(p.x*0.00071);
        float riverD = abs(p.y-riverZ) + shoreNoise*65.0;
        float riverAA = max(12.0,fwidth(riverD));
        float riverShore = (1.0-smoothstep(360.0-riverAA,360.0+riverAA,riverD)) *
          smoothstep(-30000.0,-25000.0,p.x)*(1.0-smoothstep(18000.0,22000.0,p.x)) *
          (1.0-smoothstep(70.0,120.0,world.y));
        float valleyAxis = -11000.0 + 1600.0*sin(p.y*0.00022) + 450.0*sin(p.y*0.00061);
        float brookX = valleyAxis + 180.0*sin(p.y*0.0011);
        float brookWidth = 330.0 + 90.0*cos(p.y*0.0008);
        float brook = (1.0-smoothstep(brookWidth*0.50,brookWidth*0.78,
          abs(p.x-brookX)+shoreNoise*35.0)) * smoothstep(-26000.0,-21000.0,p.y) *
          (1.0-smoothstep(17000.0,23000.0,p.y))*(1.0-smoothstep(0.0,35.0,world.y));
        float wet = max(max(coastal,lakeShore),max(riverShore,brook));
        float shore = 4.0*wet*(1.0-wet);
        col = mix(col,vec3(0.36,0.29,0.18),shore*0.72);
        float nearDetail = 1.0-smoothstep(800.0, 4000.0, dist);
        // Fade frequencies by their screen-space footprint to avoid shimmer.
        float footprint = max(fwidth(p.x), fwidth(p.y));
        float fine = 1.0-smoothstep(1.0, 5.0, footprint);
        float medium = 1.0-smoothstep(8.0, 40.0, footprint);
        // Broken field boundaries and canopy variation follow world coordinates.
        vec2 fieldUV = mat2(0.94,-0.34,0.34,0.94)*p / vec2(210.0,330.0) + warp;
        float field = hash(floor(fieldUV));
        float fieldMask = (1.0-trees)*(1.0-smoothstep(3000.0,9000.0,dist))*medium;
        col *= 1.0 + (field-0.5)*0.38*fieldMask;
        float canopy = noise(p*0.026 + warp*2.0);
        col *= 1.0 + (canopy-0.5)*0.85*trees*nearDetail*medium;
        float desertR = length((p+vec2(18500.0,15000.0))/vec2(6700.0,5200.0));
        float desert = 1.0-smoothstep(0.72,1.18,desertR);
        float dry = max(desert,smoothstep(0.64,0.83,noise(p*0.00031+23.0))*(1.0-trees)*0.4);
        vec3 sand = vec3(0.48,0.36,0.20);
        float dune = sin(p.x*0.008+p.y*0.002+noise(p*0.0007+9.0)*9.0)*0.5+0.5;
        col = mix(col, sand*(0.86+0.23*dune), dry*0.9);
        float rockMask = smoothstep(0.025,0.13,steep);
        float rockGrain = noise(p*0.065 + warp*5.0);
        float strataPhase = world.y*0.14 + noise(p*0.008)*8.0 + noise(p*0.027)*2.0;
        float strataBand = 1.0-smoothstep(0.6,2.8,fwidth(strataPhase));
        float strata = sin(strataPhase)*0.5+0.5;
        col *= 1.0 + ((rockGrain-0.5)*0.5*fine + (strata-0.5)*0.32*strataBand)*rockMask;
        col = mix(col, col*vec3(1.12,0.92,0.78), rockMask*strata*strataBand*0.3);
        col *= 1.0 + (noise(p*0.13)-0.5)*0.12*fine*(1.0-trees);
        if (detail > 0.0) {
          col *= 1.0 + (noise(p*0.018)-0.5)*0.23*nearDetail;
        }
        if (detail > 1.0) {
          col *= 1.0 + (noise(p*0.075)-0.5)*0.12*(1.0-smoothstep(100.0,800.0,dist));
        }
        // Perturb the lighting normal with a filtered, world-space height gradient.
        if (detail > 0.0) {
          float scale = 0.035;
          vec2 q = p*scale;
          float h0 = noise(q);
          vec2 grad = vec2(noise(q+vec2(0.12,0))-h0, noise(q+vec2(0,0.12))-h0);
          n = normalize(n + vec3(-grad.x,0.0,-grad.y)*5.5*medium);
          if (detail > 1.0) {
            vec2 fineQ = p*0.16;
            float base = noise(fineQ);
            vec2 fineGrad = vec2(noise(fineQ+vec2(0.15,0))-base,
              noise(fineQ+vec2(0,0.15))-base);
            n = normalize(n + vec3(-fineGrad.x,0.0,-fineGrad.y)*2.0*fine);
          }
        }
        float daylight = smoothstep(-0.14,0.12,sun.y);
        float diffuse = (mix(0.10,0.43,daylight) + 0.67*daylight*max(dot(n,sun),0.0))*terrainLight;
        col *= diffuse;
        vec3 viewDir = normalize(cameraPosition-world);
        if (wet > 0.001) {
          float sea = coastal;
          float lake = (1.0-sea)*smoothstep(20.0,26.0,depthWater);
          float river = max(riverShore,brook)*(1.0-sea);
          vec2 wp = p + warp*24.0;
          vec2 slope = waveSlope(wp,normalize(vec2(0.8,0.6)),0.055,0.65,0.12+sea*0.14,footprint);
          slope += waveSlope(wp,normalize(vec2(-0.35,0.94)),0.17,-0.9,0.08,footprint);
          if (detail > 0.0) {
            slope += waveSlope(wp,normalize(vec2(0.92,0.38)),0.48,1.4,0.075,footprint);
            slope += waveSlope(wp,normalize(vec2(-0.78,0.62)),0.31,1.1,0.065,footprint);
          }
          if (detail > 1.0) {
            slope += waveSlope(wp,normalize(vec2(0.4,-0.91)),1.7,2.1,0.04,footprint);
          }
          slope += river*waveSlope(p,vec2(1.0,0.0),0.38,-2.5,0.085,footprint);
          vec3 wn = normalize(vec3(-slope.x,1.0,-slope.y));
          float fresnel = 0.02 + 0.98*pow(1.0-max(dot(wn,viewDir),0.0),5.0);
          vec3 shallow = vec3(0.10,0.40,0.32);
          float waterDepth = max(depthWater, max(riverShore,brook)*12.0);
          vec3 waterBase = mix(shallow, water, smoothstep(3.0,45.0,waterDepth));
          waterBase *= 0.86 + 0.22*noise(p*0.009+warp*3.0);
          // Shallow water reveals a warmer, mottled bed.
          float shallows = 1.0-smoothstep(2.0,22.0,waterDepth);
          float bed = noise(p*0.07+warp*4.0);
          waterBase = mix(waterBase,vec3(0.27,0.37,0.21)*(0.8+0.3*bed),
            shallows*0.24*medium);
          waterBase *= 0.90 + 0.10*max(dot(wn,sun),0.0);
          vec3 reflected = airColor(reflect(-viewDir,wn),sun,world.y);
          vec3 halfVector = normalize(sun+viewDir);
          float glint = pow(max(dot(wn,halfVector),0.0), mix(90.0,240.0,detail*0.5));
          vec3 waterCol = mix(waterBase,reflected,clamp(fresnel,0.0,1.0));
          waterCol *= mix(0.12,1.0,daylight);
          waterCol += vec3(1.0,0.82,0.56)*glint*0.8*smoothstep(0.0,0.04,sun.y);
          float foam = shore * smoothstep(0.52,0.76,noise(p*0.10+environmentTime*0.08)) * fine;
          waterCol = mix(waterCol,vec3(0.74,0.83,0.78)*daylight,foam*0.38);
          col = mix(col,waterCol,wet);
        }
        // Paving and runway paint share the terrain surface and depth.
        float aa = max(footprint, 0.08);
        float runway = (1.0-smoothstep(47.5-aa,47.5+aa,abs(p.x))) *
          smoothstep(-2000.0-aa,-2000.0+aa,p.y)*(1.0-smoothstep(1400.0-aa,1400.0+aa,p.y));
        float apron = (1.0-smoothstep(70.0-aa,70.0+aa,abs(p.x-165.0))) *
          (1.0-smoothstep(300.0-aa,300.0+aa,abs(p.y+200.0)));
        float link = (1.0-smoothstep(60.0-aa,60.0+aa,abs(p.x-85.0))) *
          (1.0-smoothstep(16.0-aa,16.0+aa,abs(p.y+200.0)));
        float paving = max(runway,max(apron,link));
        float dash = (1.0-smoothstep(0.75-aa,0.75+aa,abs(p.x))) *
          (1.0-smoothstep(14.0-aa,14.0+aa,abs(mod(p.y+1930.0,65.0)-14.0)));
        float edge = (1.0-smoothstep(0.6-aa,0.6+aa,abs(abs(p.x)-43.0))) *
          (1.0-smoothstep(19.5-aa,19.5+aa,abs(mod(p.y+1950.0,40.0)-19.5)));
        float paint = max(dash,edge)*(1.0-smoothstep(2.0,12.0,footprint));
        col = mix(col, mix(vec3(0.055,0.065,0.075),vec3(0.75,0.74,0.66),paint),paving);
        float shadow = getShadowMask();
        #if defined(USE_SHADOWMAP) && NUM_DIR_LIGHT_SHADOWS > 0
          vec3 sc = vDirectionalShadowCoord[0].xyz / vDirectionalShadowCoord[0].w;
          float border = min(min(sc.x,1.0-sc.x),min(sc.y,1.0-sc.y));
          shadow = mix(1.0,shadow,smoothstep(0.0,0.08,border));
        #endif
        float shadowStrength = 0.48*(1.0-0.55*smoothstep(1000.0,9000.0,cameraPosition.y));
        col *= 1.0 - shadowStrength*(1.0-shadow);
        vec3 ray = normalize(world-cameraPosition);
        float transmission = airTransmission(cameraPosition,world,detail);
        // Match the atmosphere before the finite terrain boundary is reached.
        transmission *= 1.0-smoothstep(26000.0,34500.0,max(abs(world.x),abs(world.z)));
        col = mix(airColor(ray,sun,cameraPosition.y),col,transmission);
        gl_FragColor = vec4(col, 1.0);
        #include <tonemapping_fragment>
        #include <colorspace_fragment>
      }`,
  }));
  land.receiveShadow = true;
  scene.add(land);

  const box = (w: number, h: number, d: number, color: number, x: number, y: number, z: number) => {
    const obj = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), new THREE.MeshStandardMaterial({ color, roughness: 0.95 }));
    obj.position.set(x, y, z);
    scene.add(obj);
    return obj;
  };
  const dummy = new THREE.Object3D();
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
    new THREE.IcosahedronGeometry(1.16, quality === '2k' ? 2 : 1),
    new THREE.ShaderMaterial({
      transparent: true, depthWrite: false,
      uniforms: { sun: { value: solar }, samples: { value: quality === '2k' ? 8 : quality === '1k' ? 5 : 3 } },
      vertexShader: `
        uniform vec3 sun;
        varying vec3 world, localPosition, localEye, localSun;
        varying float seed;
        void main() {
          vec4 p = modelMatrix * instanceMatrix * vec4(position, 1.0);
          world = p.xyz;
          mat4 inv = inverse(modelMatrix * instanceMatrix);
          localEye = (inv * vec4(cameraPosition,1.0)).xyz;
          localSun = normalize(mat3(inv)*sun);
          localPosition = position;
          seed = dot(instanceMatrix[3].xz,vec2(0.0013,0.0007));
          gl_Position = projectionMatrix * viewMatrix * p;
        }`,
      fragmentShader: `
        ${ATMOSPHERE}
        uniform vec3 sun;
        uniform float samples;
        varying vec3 world, localPosition, localEye, localSun;
        varying float seed;
        float hash3(vec3 p) {
          p = fract(p*0.1031);
          p += dot(p,p.yzx+33.33);
          return fract((p.x+p.y)*p.z);
        }
        float noise3(vec3 p) {
          vec3 i = floor(p), f = fract(p);
          f = f*f*(3.0-2.0*f);
          return mix(
            mix(mix(hash3(i),hash3(i+vec3(1,0,0)),f.x),
                mix(hash3(i+vec3(0,1,0)),hash3(i+vec3(1,1,0)),f.x),f.y),
            mix(mix(hash3(i+vec3(0,0,1)),hash3(i+vec3(1,0,1)),f.x),
                mix(hash3(i+vec3(0,1,1)),hash3(i+vec3(1,1,1)),f.x),f.y),f.z);
        }
        float density(vec3 p) {
          vec3 q = p*2.7 + vec3(seed,seed*0.37,seed*0.71);
          float turbulence = noise3(q)*0.72 + noise3(q*2.1+7.0)*0.28;
          return smoothstep(0.0,0.5,1.0-dot(p,p)+(turbulence-0.5)*0.85-0.18);
        }
        void main() {
          vec3 ray = normalize(localPosition-localEye);
          float b = dot(localEye,ray);
          float disc = b*b-dot(localEye,localEye)+1.21;
          if (disc <= 0.0) discard;
          float start = max(0.0,-b-sqrt(disc));
          float end = -b+sqrt(disc);
          float stepSize = max(0.0,end-start)/samples;
          vec3 color = vec3(0.0);
          float alpha = 0.0;
          for (int i=0; i<8; i++) {
            if (float(i)>=samples) break;
            vec3 p = localEye + ray*(start+(float(i)+0.5)*stepSize);
            float d = density(p);
            float a = 1.0-exp(-d*stepSize*2.0);
            float shade = density(p+localSun*0.28);
            float light = clamp(0.78+p.y*0.16-shade*0.38,0.2,1.0);
            vec3 lit = mix(vec3(0.40,0.49,0.60),vec3(1.0,0.98,0.93),light);
            color += (1.0-alpha)*a*lit;
            alpha += (1.0-alpha)*a;
          }
          if (alpha < 0.01) discard;
          float transmission = airTransmission(cameraPosition,world,1.0);
          vec3 air = airColor(normalize(world-cameraPosition),sun,cameraPosition.y);
          float daylight = smoothstep(-0.14,0.12,sun.y);
          vec3 cloudColor = color/alpha * mix(vec3(0.08,0.10,0.18),vec3(1.0),daylight);
          gl_FragColor = vec4(mix(air,cloudColor,transmission),alpha);
          #include <tonemapping_fragment>
          #include <colorspace_fragment>
        }`,
    }), cloudCount,
  );
  for (let i = 0; i < cloudCount; i++) {
    const cluster = Math.floor(i / 8);
    const lobe = i % 8;
    const x = Math.sin(cluster * 2.4) * (5000 + (cluster % 4) * 2600);
    const z = Math.cos(cluster * 2.4) * (5000 + (cluster % 4) * 2600);
    const tower = lobe > 4;
    dummy.position.set(x + (random() - 0.5) * (tower ? 430 : 1050),
      1700 + (cluster % 5) * 410 + (tower ? 90 + random()*130 : random()*45),
      z + (random() - 0.5) * 650);
    dummy.rotation.set(0, random() * 6.28, 0);
    dummy.scale.set(tower ? 140+random()*130 : 240+random()*250,
      tower ? 110+random()*140 : 55+random()*65, 150+random()*220);
    dummy.updateMatrix();
    clouds.setMatrixAt(i, dummy.matrix);
  }
  scene.add(clouds);
  return sky;
}

/** The animation clock advances only when the flight loop is running. */
export function updateEnvironment(sky: THREE.Mesh, elapsed: number): void {
  sky.userData.environmentTime.value = elapsed;
}

export function setWorldHour(sky: THREE.Mesh, hour: number): void {
  sky.userData.setHour(hour);
}

/** Keep the local shadow map centred on the projected scene object. */
export function createShadowTracker(scene: THREE.Scene, quality: Quality): (position: THREE.Vector3) => void {
  const light = scene.getObjectByName('world-sun') as THREE.DirectionalLight;
  const solar = light.userData.solar as THREE.Vector3;
  const camera = light.shadow.camera;
  const extent = quality === '2k' ? 350 : quality === '1k' ? 450 : 650;
  camera.left = camera.bottom = -extent;
  camera.right = camera.top = extent;
  const target = new THREE.Vector3();
  const step = 2*extent / light.shadow.mapSize.x;
  return position => {
    if (solar.y <= 0.01) return;
    let height = Math.max(0, position.y);
    let x = position.x, z = position.z;
    for (let i = 0; i < 4; i++) {
      x = position.x - solar.x/solar.y * (position.y-height);
      z = position.z - solar.z/solar.y * (position.y-height);
      height = terrainHeight(x,z);
    }
    x = Math.round(x/step)*step;
    z = Math.round(z/step)*step;
    target.set(x, height, z);
    const distance = Math.max(4000, (position.y-height)/solar.y + 2000);
    light.target.position.copy(target);
    light.position.copy(target).addScaledVector(solar, distance);
    camera.near = Math.max(1, distance - Math.max(3000, (position.y-height)/solar.y + 1000));
    camera.far = distance + 3000;
    camera.updateProjectionMatrix();
  };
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
    if (o instanceof THREE.DirectionalLight) o.shadow.dispose();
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
