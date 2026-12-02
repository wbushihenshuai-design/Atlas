'use strict';
/* <<core:halo */
/* 声环 · HI JARVIS Unified Cosmic Particle Core (Three.js + Custom GLSL, v6):
   1. Unified Morph Coordinates:
      - Inner woven silk & outer dot-matrix share one integrated angular phase and periodic targets
        across Idle Circle, Infinity (∞), and Soundwave;
      - Locked front-facing orientation (no 3D drag-flip turning the inner ring into a detached vertical oval).
   2. Refined Morph States:
      - Idle:      360° seamless circular ring + organically connected outer dot-matrix halo;
      - Listening: Unified 3D Infinity Symbol (∞) with outer stardust diffusing directly out of the ∞ ribbon skin;
      - Speaking:  Low-profile, sleek horizontal Acoustic Soundwave (音波纹, gentle ±0.15..0.24 amplitude);
   3. Centered `#brainWin` Particle-to-Glass Transformation:
      - When `#brainWin` opens in the center, ALL foreground particles morph into `#brainWin`'s centered
        rounded-rectangle frame and dissolve cleanly (`后面的就消失`) as the frosted glass window crystallizes;
      - When `#brainWin` closes, the window vanishes and particles re-form from the centered frame right back
        into the central `HI JARVIS` ring!
   4. Subtle Deep-Cosmos Parallax Starfield drifting quietly in the background. */
SKCORES.halo = function () {
  const TAU = Math.PI * 2;
  const lite = typeof small !== 'undefined' && small;

  const cosmosGrp = new THREE.Group();
  scene.add(cosmosGrp);
  /* Group transforms AND per-particle morph coordinates must agree across foreground layers. */
  const grp = new THREE.Group();
  scene.add(grp);

  const rng = skSeeded(20261126);

  const HU = {
    uTime: { value: 0 },
    uPhase: { value: 0 },
    uFlowPhase: { value: 0 },
    uAudio: { value: 0 },
    uBandLow: { value: 0 },
    uBandMid: { value: 0 },
    uBandHigh: { value: 0 },
    uListen: { value: 0 },      // 0..1 morph to Infinity symbol (∞)
    uSpeak: { value: 0 },       // 0..1 morph to sleek horizontal Soundwave (音波纹)
    uThink: { value: 0 },       // 0..1 thinking speed boost
    uBrainMorph: { value: 0 },  // 0..1 morph ALL core particles into centered #brainWin & dissolve behind glass!
    uBrainRect: { value: new THREE.Vector4(0, 0, 1.85, 1.72) }, // cx, cy, halfW, halfH in z=0 world space
    uPixel: U.uPixel,
    uFade: { value: 0 },
    uZoom: { value: 1 },
  };

  const SHARED_GLSL = `
    /* Rich Zero-Green Aurora Palette (Coral-Orange -> Peach-Gold -> Rose-Orchid -> Royal Sapphire -> Cerulean) */
    vec3 auroraStop(float t) {
      t = fract(t);
      vec3 c0 = vec3(1.00, 0.44, 0.23); /* sunset coral-orange */
      vec3 c1 = vec3(1.00, 0.71, 0.38); /* warm amber peach-gold */
      vec3 c2 = vec3(0.93, 0.52, 0.80); /* luminous rose-orchid */
      vec3 c3 = vec3(0.20, 0.46, 0.98); /* deep royal sapphire */
      vec3 c4 = vec3(0.38, 0.76, 1.00); /* crisp cerulean ice-blue */
      vec3 c5 = vec3(0.96, 0.48, 0.54); /* warm coral-rose bridge */
      float s = t * 6.0;
      int idx = int(floor(s));
      float f = smoothstep(0.0, 1.0, fract(s));
      if (idx == 0) return mix(c0, c1, f);
      if (idx == 1) return mix(c1, c2, f);
      if (idx == 2) return mix(c2, c3, f);
      if (idx == 3) return mix(c3, c4, f);
      if (idx == 4) return mix(c4, c5, f);
      return mix(c5, c0, f);
    }

    vec3 haloColor(float huePhase, float outerMix, float highlight) {
      vec3 base = auroraStop(huePhase);
      vec3 deeper = base * vec3(0.94, 0.86, 0.96);
      vec3 c = mix(base, deeper, clamp(outerMix, 0.0, 1.0) * 0.45);
      /* Preserve rich chromatic saturation; kiss only sharpest rim with warm pearl */
      float pearl = pow(clamp(highlight, 0.0, 1.0), 2.2) * 0.24;
      return mix(c, vec3(1.00, 0.97, 0.94), pearl);
    }

    vec2 circleRadii(float angle) {
      float leftSwell = 0.5 + 0.5 * cos(angle - 2.55);
      float audioRip = uAudio * (0.016 * sin(8.0 * angle - uTime * 14.0) + 0.010 * cos(14.0 * angle + uTime * 20.0));
      return vec2(
        0.745 - 0.028 * leftSwell + 0.014 * sin(2.0 * angle - uPhase * 1.1) + audioRip,
        1.055 + 0.024 * leftSwell + 0.010 * cos(2.0 * angle + uPhase * 0.8) + uAudio * 0.022
      );
    }

    /* Twist the closed circle 180° in 3D around the X axis — exactly like physically
       twisting a circular silk ribbon into a figure-8 ("拧麻花") in your hands:
         morph=0 -> twist=0 everywhere -> the exact flat idle circle;
         morph=1 -> theta=pi/2 crosses the center FRONT (z>0, top-right -> bottom-left),
                    theta=3pi/2 crosses it BACK (z<0, top-left -> bottom-right).
       Every intermediate morph swings the left semicircle smoothly through Z space:
       zero cusp, zero collapse, zero seam break (twist is 2pi-periodic). */
    vec3 twistedCorePoint(float angle, float radius, float morph) {
      float st = sin(angle), ct = cos(angle);
      float twist = morph * 1.57079633 * (1.0 - ct);
      float den = 1.0 + 0.18 * morph * st * st;   /* teardrop loop fullness */
      float ax = mix(radius, 1.54, morph);
      float ay = mix(radius, 1.06, morph);
      float az = 0.58 * morph;                    /* unmistakable over/under separation */
      vec3 p = vec3(ax * ct / den, ay * st * cos(twist), az * st * sin(twist));
      /* Subtle flattering pitch (~7°) so the braid thickness reads; exactly 0 at morph=0. */
      float pitch = 0.12 * morph;
      float cp = cos(pitch), sp = sin(pitch);
      return vec3(p.x, p.y * cp - p.z * sp, p.y * sp + p.z * cp);
    }

    /* True 3D twisted ribbon frame: center + unit cross-section axis (replaces the old
       flat vec2 normal). The cross-section rides the X-axis twist (wide woven face on
       the outer loops, sleek edge-on braid at the center X) plus a sculptural roll wave;
       Gram-Schmidt against the analytic-quality symmetric-difference tangent keeps it
       unit-length and perpendicular to T everywhere — it can never collapse to zero. */
    void closedCoreCurve(float angle, float radius, float morph, out vec3 center, out vec3 ribbonAxis) {
      center = twistedCorePoint(angle, radius, morph);
      float eps = 0.002;
      vec3 T = normalize(twistedCorePoint(angle + eps, radius, morph)
                       - twistedCorePoint(angle - eps, radius, morph));
      float st = sin(angle), ct = cos(angle);
      float twist = morph * 1.57079633 * (1.0 - ct);
      vec3 radial = vec3(ct, st * cos(twist), st * sin(twist));
      float pitch = 0.12 * morph;
      float cp = cos(pitch), sp = sin(pitch);
      radial = vec3(radial.x, radial.y * cp - radial.z * sp, radial.y * sp + radial.z * cp);
      vec3 R = normalize(radial - T * dot(radial, T));
      float roll = morph * 0.30 * st;   /* half-turn sculptural wave: 0 at tips & crossings */
      ribbonAxis = R * cos(roll) + cross(T, R) * sin(roll);
    }

    /* Fold a closed angular domain onto the wave without an atan / 2pi cut.
       Both semicircles cover the full width at uniform density and meet at the tips. */
    float waveCoordinate(float angle) {
      return 1.0 - (2.0 / 3.14159265) * acos(clamp(cos(angle), -1.0, 1.0));
    }

    /* Exact arclength rounded-rectangle target for centered #brainWin transformation */
    vec3 brainCardTarget(float perimU, float seedA, float seedB, vec4 rect, float t) {
      float hw = rect.z;
      float hh = rect.w;
      float rc = min(0.14, min(hw, hh) * 0.25);
      if (seedB < 0.74) {
        /* 74% condense onto the glowing rounded-rectangle glass frame */
        float lx = max(hw - rc, 0.01);
        float ly = max(hh - rc, 0.01);
        float arc = 1.5707963 * rc;
        float segW = 2.0 * lx;
        float segH = 2.0 * ly;
        float totalP = 2.0 * (segW + segH) + 4.0 * arc;
        float d = fract(perimU + t * 0.025) * totalP;
        vec2 pt;
        if (d < segW) {
          pt = vec2(-lx + d, hh);
        } else if ((d -= segW) < arc) {
          float a = 1.5707963 - (d / rc);
          pt = vec2(lx + cos(a) * rc, ly + sin(a) * rc);
        } else if ((d -= arc) < segH) {
          pt = vec2(hw, ly - d);
        } else if ((d -= segH) < arc) {
          float a = -(d / rc);
          pt = vec2(lx + cos(a) * rc, -ly + sin(a) * rc);
        } else if ((d -= arc) < segW) {
          pt = vec2(lx - d, -hh);
        } else if ((d -= segW) < arc) {
          float a = -1.5707963 - (d / rc);
          pt = vec2(-lx + cos(a) * rc, -ly + sin(a) * rc);
        } else if ((d -= arc) < segH) {
          pt = vec2(-hw, -ly + d);
        } else {
          d -= segH;
          float a = 3.14159265 - (d / rc);
          pt = vec2(-lx + cos(a) * rc, ly + sin(a) * rc);
        }
        vec2 jitter = vec2(seedA - 0.5, fract(seedA * 19.7) - 0.5) * 0.032;
        return vec3(rect.x + pt.x + jitter.x, rect.y + pt.y + jitter.y, 0.02);
      } else {
        /* 26% sweep across the frosted glass surface as it condenses */
        vec2 uv = vec2(fract(perimU * 11.3 + seedA) * 2.0 - 1.0, fract(seedA * 23.7 + perimU) * 2.0 - 1.0);
        return vec3(rect.x + uv.x * (hw * 0.96), rect.y + uv.y * (hh * 0.94), 0.01);
      }
    }
  `;

  const DOT_FRAG = `
    varying vec3 vC;
    varying float vA;
    void main() {
      if (vA <= 0.002) discard;
      vec2 q = gl_PointCoord - 0.5;
      float d2 = dot(q, q) * 4.0;
      if (d2 > 1.0) discard;
      float core = smoothstep(1.0, 0.20, d2);
      gl_FragColor = vec4(vC * vA * core, 1.0);
    }
  `;

  /* ---- 0. Subtle Drifting Deep-Cosmos Starfield ---- */
  const N_STARS = lite ? 750 : 1500;
  const starPos = new Float32Array(N_STARS * 3);
  const starMeta = new Float32Array(N_STARS * 3);
  for (let i = 0; i < N_STARS; i++) {
    const layer = rng();
    const z = -6.0 - layer * 18.0;
    starPos.set([(rng() * 2 - 1) * 16.0, (rng() * 2 - 1) * 10.0, z], i * 3);
    starMeta.set([layer, rng(), rng()], i * 3);
  }
  const starGeo = new THREE.BufferGeometry();
  starGeo.setAttribute('position', new THREE.BufferAttribute(starPos, 3));
  starGeo.setAttribute('aSt', new THREE.BufferAttribute(starMeta, 3));
  const starMat = new THREE.ShaderMaterial({
    uniforms: HU,
    vertexShader: `
      uniform float uTime, uPixel, uFade;
      attribute vec3 aSt;
      varying vec3 vC;
      varying float vA;
      void main() {
        float layer = aSt.x;
        float sd = aSt.y;
        float temp = aSt.z;
        float speedX = 0.026 * (1.15 - 0.65 * layer);
        float speedY = 0.006 * (1.10 - 0.55 * layer);
        vec3 p = position;
        p.x = mod(p.x - uTime * speedX + 16.0, 32.0) - 16.0;
        p.y = mod(p.y + uTime * speedY + 10.0, 20.0) - 10.0;

        vec4 mv = modelViewMatrix * vec4(p, 1.0);
        gl_Position = projectionMatrix * mv;

        vec3 warmStar = vec3(1.00, 0.88, 0.72);
        vec3 coolStar = vec3(0.76, 0.88, 1.00);
        vec3 whiteStar = vec3(0.94, 0.96, 1.00);
        vC = temp < 0.25 ? warmStar : (temp < 0.65 ? coolStar : whiteStar);

        float mag = pow(sd, 3.2);
        float tw = 0.78 + 0.22 * sin(uTime * (0.45 + sd * 1.6) + temp * 40.0);
        float centerClear = smoothstep(0.55, 1.85, length(p.xy * (-6.8 / p.z)));
        vA = (0.045 + 0.17 * mag) * tw * (0.45 + 0.55 * centerClear) * uFade;
        gl_PointSize = (0.85 + 1.15 * mag) * uPixel * (10.5 / -mv.z);
      }
    `,
    fragmentShader: DOT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const cosmosPts = new THREE.Points(starGeo, starMat);
  cosmosPts.frustumCulled = false;
  cosmosPts.renderOrder = -50;
  cosmosGrp.add(cosmosPts);

  /* ---- 1. Inner Woven Lattice Ribbon (Circle <-> ∞ <-> Sleek Soundwave <-> Centered Brain Card) ---- */
  const NA = lite ? 480 : 720;
  const NR = lite ? 56 : 84;
  const N_RIB = NA * NR;
  const ribAttr = new Float32Array(N_RIB * 4);
  {
    let idx = 0;
    for (let ia = 0; ia < NA; ia++) {
      const th = (ia / NA) * TAU;
      for (let ir = 0; ir < NR; ir++) {
        ribAttr.set([th, ir / (NR - 1), (ia + ir) % 3, rng()], idx * 4);
        idx++;
      }
    }
  }
  const ribGeo = new THREE.BufferGeometry();
  ribGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(N_RIB * 3), 3));
  ribGeo.setAttribute('aG', new THREE.BufferAttribute(ribAttr, 4));
  ribGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 10);

  const ribMat = new THREE.ShaderMaterial({
    uniforms: HU,
    vertexShader: `
      uniform float uTime, uPhase, uFlowPhase, uAudio, uBandLow, uBandMid, uBandHigh;
      uniform float uListen, uSpeak, uThink, uBrainMorph;
      uniform vec4 uBrainRect;
      uniform float uPixel, uFade, uZoom;
      attribute vec4 aG;
      varying vec3 vC;
      varying float vA;
      ${SHARED_GLSL}
      void main() {
        float th = aG.x;
        float u = aG.y;
        float strand = aG.z;
        float sd = aG.w;

        /* === A. IDLE: 360-deg Seamless Circular Woven Ring === */
        float a = th + uFlowPhase;
        float leftSwell = 0.5 + 0.5 * cos(a - 2.55);
        vec2 radii = circleRadii(a);
        float rInner = radii.x, rOuter = radii.y;

        float spiral1 = sin(u * 3.14159265 + 2.0 * a - uPhase * 1.20);
        float spiral2 = cos(u * 4.71238898 - 3.0 * a + uPhase * 0.88 + strand * 0.7);
        float uWarped = clamp(u + 0.13 * spiral1 * sin(u * 3.14159265), 0.0, 1.0);
        float outerFray = (sd - 0.35) * 0.055 * pow(u, 2.4);
        float rCirc = mix(rInner, rOuter, uWarped) + outerFray;
        vec3 pCirc = vec3(cos(a) * rCirc, sin(a) * rCirc, 0.045 * spiral1 + 0.024 * spiral2);

        float ridge1 = pow(clamp(1.0 - abs(spiral1), 0.0, 1.0), 3.2);
        float ridge2 = pow(clamp(0.5 + 0.5 * spiral2, 0.0, 1.0), 4.2);
        float innerRim = pow(1.0 - u, 4.2);
        float hiCirc = clamp(ridge1 * 0.65 + ridge2 * 0.35 + innerRim * 0.85 + leftSwell * 0.20, 0.0, 1.0);
        /* Controlled additive alpha so multi-color aurora silk stays richly saturated without blowing out white */
        float alphaCirc = 0.085 + 0.19 * ridge1 + 0.12 * ridge2 + 0.19 * innerRim + 0.06 * leftSwell;

        /* === B. LISTENING / THINKING: Seamless 3D Infinity Symbol === */
        float tInf = a;
        float infBandW = 0.25 + 0.05 * sin(2.0 * tInf - uPhase * 1.5) + uAudio * 0.07;
        float infSpiral = sin(u * 3.14159265 + 2.0 * tInf - uPhase * 2.0);
        float infFray = (sd - 0.5) * 0.045 * pow(abs(u * 2.0 - 1.0), 2.2);
        float uInf = (u - 0.5) + 0.11 * infSpiral * sin(u * 3.14159265) + infFray;
        float micWave = uAudio * 0.032 * sin(10.0 * tInf - uTime * 18.0);
        float infRidge = pow(clamp(1.0 - abs(infSpiral), 0.0, 1.0), 3.0);
        float infEdge = pow(1.0 - abs(u * 2.0 - 1.0), 1.4);
        float hiInf = clamp(infRidge * 0.72 + (1.0 - infEdge) * 0.45 + uAudio * 0.30, 0.0, 1.0);
        float alphaInf = (0.10 + 0.22 * infRidge + 0.11 * infEdge) * (0.95 + 0.30 * uAudio);

        /* === C. SPEAKING: Smooth Luminous Aurora Silk Veils (Image 2 Exact Shape & Color) === */
        float xNorm = waveCoordinate(a);
        float xWave = xNorm * 1.78;
        /* Tight horizontal pinch -> razor-sharp horizontal tips at y=0 on both ends */
        float tipPinch = pow(max(0.0, 1.0 - xNorm * xNorm), 3.0);
        float centerBell = exp(-xNorm * xNorm * 6.2);
        float centerCore = exp(-xNorm * xNorm * 11.0);
        float veil = mod(strand + floor(u * 1.999) * 2.0, 4.0);
        float vU = fract(u * 2.0);

        float eVoice = clamp(0.28 + 0.95 * uBandLow + 0.58 * uBandMid + 0.45 * uAudio, 0.24, 1.35);
        float yCrest = 0.0;
        vec3 cWave = vec3(1.0);
        if (veil < 0.5) {
          /* Veil 0: Vivid Royal Sapphire -> Cerulean upward/right silk arch */
          float w0 = sin(xWave * 2.6 - uTime * 3.6 + 0.35) + 0.52 * sin(xWave * 5.6 - uTime * 5.8 + 0.4);
          yCrest = (0.008 * tipPinch + (0.26 * eVoice) * centerBell) * w0;
          cWave = mix(vec3(0.16, 0.44, 1.00), vec3(0.45, 0.80, 1.00), pow(vU, 2.0));
        } else if (veil < 1.5) {
          /* Veil 1: Warm Sunset Coral-Orange -> Golden Amber counter-veil */
          float w1 = sin(xWave * 2.2 + uTime * 3.2 + 2.65) + 0.44 * cos(xWave * 4.9 - uTime * 4.9);
          yCrest = (0.008 * tipPinch + (0.23 * eVoice) * centerBell) * w1;
          cWave = mix(vec3(1.00, 0.40, 0.16), vec3(1.00, 0.78, 0.42), pow(vU, 1.8));
        } else if (veil < 2.5) {
          /* Veil 2: Luminous Rose-Coral -> Warm Pearl inner ribbon */
          float w2 = sin(xWave * 3.3 - uTime * 4.3 + 4.35) + 0.32 * sin(xWave * 6.4 + uTime * 6.8);
          yCrest = (0.006 * tipPinch + (0.15 * eVoice) * centerBell) * w2;
          cWave = mix(vec3(1.00, 0.52, 0.66), vec3(1.00, 0.92, 0.80), pow(vU, 1.6));
        } else {
          /* Veil 3: Pinched Horizon Baseline Filament (coral left -> warm gold center -> sapphire right) */
          float w3 = sin(xWave * 2.0 + uTime * 2.5 - 0.6);
          yCrest = (0.004 + 0.042 * eVoice * centerBell) * tipPinch * w3;
          vec3 cLeft = vec3(1.00, 0.48, 0.32);
          vec3 cMid = vec3(1.00, 0.90, 0.72);
          vec3 cRight = vec3(0.32, 0.66, 1.00);
          cWave = xNorm < 0.0 ? mix(cLeft, cMid, clamp(xNorm + 1.0, 0.0, 1.0)) : mix(cMid, cRight, clamp(xNorm, 0.0, 1.0));
        }

        float yBase = -0.10 * yCrest;
        float yWavePos = mix(yBase, yCrest, pow(vU, 0.86));
        float zWave = 0.022 * tipPinch * sin(xWave * 2.4 + veil * 1.5 - uTime * 2.6);
        vec3 pWave = vec3(xWave, yWavePos, zWave);

        /* Continuous grain-free silk body + crisp 1.5px glowing rim + warm central heart */
        float razorRim = pow(vU, 16.0);
        float heartGlow = centerCore * exp(-abs(yWavePos) * 14.0);
        cWave = mix(cWave, vec3(1.00, 0.94, 0.84), clamp(heartGlow * 0.68 + razorRim * 0.25, 0.0, 0.82));
        float sheerVeil = (0.026 + 0.048 * pow(vU, 1.55)) * (0.65 + 0.85 * centerBell);
        float endFade = smoothstep(0.0, 0.20, 1.0 - abs(xNorm));
        float hiWave = clamp(razorRim * 0.90 + heartGlow * 0.85, 0.0, 1.0);
        float alphaWave = (sheerVeil + 0.34 * razorRim + 0.075 * heartGlow) * endFade * (0.92 + 0.28 * eVoice);

        float circleMid = (rInner + rOuter) * 0.5;
        vec3 spine;
        vec3 ribbonAxis;
        closedCoreCurve(a, circleMid, uListen, spine, ribbonAxis);
        /* Interpolate signed widths in the current 3D contour frame, rather than
           interpolating two opposing cross-sections until they cancel to zero.
           The silk undulation rides the ribbon axis (never world Z) so it cannot
           cancel the edge-on braid width at the center crossings. */
        float silkWave = 0.018 * cos(u * 3.14159265 + 2.0 * tInf);
        float widthOffset = mix(rCirc - circleMid, uInf * infBandW + micWave + silkWave, uListen);
        float ribbonZ = mix(pCirc.z, 0.0, uListen);
        vec3 pRibbon = spine + ribbonAxis * widthOffset + vec3(0.0, 0.0, ribbonZ);
        vec3 corePos = mix(pRibbon, pWave, uSpeak) * uZoom;
        /* 3D over/under depth shading: the front crossing strand (z>0) stays pearl-bright
           and crisp while the back strand (z<0) recesses to ~0.56x, so the twisted braid
           reads at a single glance even under additive blending. */
        float depthFront = smoothstep(-0.45, 0.45, spine.z);
        float depthGain = mix(1.0, mix(0.45, 1.32, depthFront), uListen);
        /* Extra occlusion right at the X: the back strand dips further so the front
           strand visibly slices OVER it (crisp braided read at a single glance). */
        float xProx = 1.0 - smoothstep(0.10, 0.60, length(spine.xy));
        depthGain *= mix(1.0, mix(0.72, 1.0, depthFront), uListen * xProx);
        float depthPearl = uListen * depthFront;

        /* === D. CENTERED #brainWin TRANSFORMATION AND DISSOLVE BEHIND GLASS === */
        float bmRaw = clamp((uBrainMorph / 0.76) * 1.22 - sd * 0.22, 0.0, 1.0);
        float bm = bmRaw * bmRaw * (3.0 - 2.0 * bmRaw);
        vec3 cardPos = brainCardTarget(th / 6.2831853, sd, u, uBrainRect, uTime);
        float flight = sin(bm * 3.14159265);
        vec3 swirl = vec3(cos(th + sd * 6.0) * 0.14, sin(th + sd * 6.0) * 0.14, 0.16) * flight;
        vec3 finalPos = mix(corePos, cardPos, bm) + swirl;

        vec4 mv = modelViewMatrix * vec4(finalPos, 1.0);
        gl_Position = projectionMatrix * mv;

        float hi = mix(mix(hiCirc, clamp(hiInf + depthPearl * 0.30, 0.0, 1.0), uListen), hiWave, uSpeak);
        float baseAlpha = mix(mix(alphaCirc, alphaInf * depthGain, uListen), alphaWave, uSpeak);
        float huePhase = fract((a - 2.45) / 6.2831853 + strand * 0.065 + u * 0.08 - uPhase * 0.03);
        vec3 cRing = haloColor(huePhase, u * 0.45, hi);
        cRing = mix(cRing, vec3(1.00, 0.97, 0.94), depthPearl * 0.30);   /* pearl-kissed front crest */
        vec3 cCore = mix(cRing, mix(cWave, vec3(1.0, 0.96, 0.90), razorRim * 0.28), uSpeak);
        vec3 cGlass = auroraStop(0.5 - 0.38 * (cardPos.x / max(uBrainRect.z, 0.1)));
        vC = mix(cCore, mix(cGlass, vec3(0.90, 0.95, 1.00), 0.45), bm * 0.85);

        /* Dissolve completely to 0 once #brainWin frosted glass crystallizes */
        float vanishBehindGlass = smoothstep(0.98, 0.60, uBrainMorph);
        float transitBoost = 1.0 + 0.65 * flight;
        float bandEnv = mix(smoothstep(0.0, 0.04, u) * smoothstep(1.0, 0.74, u), 1.0, max(max(uListen, uSpeak), bm));
        vA = baseAlpha * bandEnv * transitBoost * vanishBehindGlass * uFade;
        float ptRing = 1.28 + 0.62 * hi + 0.22 * sd;
        /* Soft 2.1px silk sprites in speaking mode fuse adjacent points into smooth continuous silk veils (zero dot grain!) */
        float ptWave = 2.05 - 0.65 * razorRim;
        gl_PointSize = (mix(ptRing, ptWave, uSpeak) + 0.55 * flight) * uPixel * (6.8 / -mv.z);
      }
    `,
    fragmentShader: DOT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const ribPts = new THREE.Points(ribGeo, ribMat);
  ribPts.frustumCulled = false;
  ribPts.renderOrder = 912;
  grp.add(ribPts);

  /* ---- 2. Unified Outer Dot-Matrix Cloud (starts INSIDE ribbon so ZERO gap in Circle / ∞ / Soundwave!) ---- */
  const GRID_N = lite ? 196 : 264;
  const haloCoords = [];
  const haloMeta = [];
  for (let gx = 0; gx < GRID_N; gx++) {
    for (let gy = 0; gy < GRID_N; gy++) {
      const x = ((gx + 0.5) / GRID_N * 2 - 1) * 1.94;
      const y = ((gy + 0.5) / GRID_N * 2 - 1) * 1.94;
      const r = Math.hypot(x, y);
      /* Start at r = 0.88 (well INSIDE the 0.745..1.025 inner ribbon!) -> 100% seamless radial handoff! */
      if (r < 0.88 || r > 1.92) continue;
      const s = (r - 0.88) / 1.04; // 0 inside ribbon, 1 at outer edge
      const h = rng();
      const keep = Math.pow(1 - s * 0.82, 1.15);
      if (h > keep * 0.96 + 0.04) continue;
      haloCoords.push(x, y, (rng() - 0.5) * 0.04);
      const angle = (Math.atan2(y, x) + TAU) % TAU;
      haloMeta.push(angle, s, rng(), rng());
    }
  }
  const haloGeo = new THREE.BufferGeometry();
  haloGeo.setAttribute('position', new THREE.Float32BufferAttribute(haloCoords, 3));
  haloGeo.setAttribute('aM', new THREE.Float32BufferAttribute(haloMeta, 4));
  haloGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 10);

  const haloMat = new THREE.ShaderMaterial({
    uniforms: HU,
    vertexShader: `
      uniform float uTime, uPhase, uFlowPhase, uAudio, uBandLow, uBandMid, uBandHigh;
      uniform float uListen, uSpeak, uThink, uBrainMorph;
      uniform vec4 uBrainRect;
      uniform float uPixel, uFade, uZoom;
      attribute vec4 aM;
      varying vec3 vC;
      varying float vA;
      ${SHARED_GLSL}
      float h21(vec2 p) {
        p = fract(p * vec2(123.34, 456.21));
        p += dot(p, p + 45.32);
        return fract(p.x * p.y);
      }
      float vnoise(vec2 p) {
        vec2 i = floor(p), f = fract(p);
        f = f * f * (3.0 - 2.0 * f);
        return mix(mix(h21(i), h21(i + vec2(1.0, 0.0)), f.x),
                   mix(h21(i + vec2(0.0, 1.0)), h21(i + vec2(1.0, 1.0)), f.x), f.y);
      }
      void main() {
        float ang0 = aM.x;
        float s = aM.y;
        float sd1 = aM.z;
        float sd2 = aM.w;

        /* === 1. Idle Circular Dot-Matrix Halo (overlaps inner ribbon 0.88..1.05 seamlessly) === */
        float ang = ang0 + uFlowPhase;
        float r0 = length(position.xy);
        vec2 xy = vec2(cos(ang), sin(ang)) * r0;

        float waveRing = exp(-pow((r0 - (1.42 + 0.04 * sin(2.0 * ang - uPhase * 0.9) + uAudio * 0.10)) / 0.13, 2.0));
        float glint6 = exp(-pow(sin((ang + 1.5708) * 0.5) * 2.0, 2.0) / 0.022) * exp(-pow((r0 - 1.44) / 0.042, 2.0));
        float glint3 = exp(-pow(sin((ang - 0.02) * 0.5) * 2.0, 2.0) / 0.016) * exp(-pow((r0 - 1.40) / 0.036, 2.0));
        float n = vnoise(xy * 3.4 + vec2(uPhase * 0.35, -uPhase * 0.25));
        float radialReach = 0.64 + 0.30 * n + 0.24 * uAudio + 0.14 * waveRing;
        float innerBlend = smoothstep(0.0, 0.09, s);
        float visCirc = innerBlend * smoothstep(radialReach + 0.12, radialReach - 0.24, s);
        vec3 pCirc = vec3(xy * (1.0 + uAudio * 0.04 * sin(r0 * 10.0 - uTime * 14.0)), position.z);

        /* === 2. Listening Infinity Connected Stardust (diffuses directly from ribbon spine, 0 gap) === */
        float tInf = ang;
        vec3 infC;
        vec3 infAxis;
        closedCoreCurve(tInf, 0.9, 1.0, infC, infAxis);
        float sideSign = sd1 < 0.5 ? -1.0 : 1.0;
        vec3 dirN = infAxis * sideSign;
        float outFactor = smoothstep(-0.25, 0.25, dot(normalize(infC + vec3(1e-4, 0.0, 0.0)), dirN));
        /* Starts at 0.04 (inside the +/-0.105 woven infinity band) so inner and outer dots are 100% fused */
        float maxReach = mix(0.16 + 0.08 * n, 0.46 + 0.18 * n + 0.16 * uAudio, outFactor);
        float infDist = 0.04 + pow(s, 1.30) * maxReach;

        /* === 3. Speaking Ultra-Sheer Aurora Glow (tucked tightly to keep wave slender like Image 2) === */
        float xNorm = waveCoordinate(ang);
        float xW = xNorm * 1.88;
        float spEnv = pow(max(0.0, 1.0 - xNorm * xNorm), 2.10);
        float ySpine = spEnv * (0.015 + 0.055 * uBandLow) * sin(xW * 2.3 - uTime * 3.5);
        float mistDist = (0.004 + pow(s, 2.0) * (0.048 + 0.060 * uBandMid)) * spEnv;
        vec3 pWave = vec3(xW, ySpine + (sd1 < 0.5 ? -1.0 : 1.0) * mistDist, (sd2 - 0.5) * 0.03);

        vec2 radii = circleRadii(ang);
        float circleMid = (radii.x + radii.y) * 0.5;
        vec3 spine;
        vec3 ribbonAxis;
        closedCoreCurve(ang, circleMid, uListen, spine, ribbonAxis);
        float widthOffset = mix(length(pCirc.xy) - circleMid, sideSign * infDist, uListen);
        vec3 pRibbon = spine + ribbonAxis * widthOffset
                     + vec3(0.0, 0.0, mix(pCirc.z, (sd2 - 0.5) * 0.06, uListen));
        vec3 corePos = mix(pRibbon, pWave, uSpeak) * uZoom;
        /* Stardust follows the same 3D braid: recessed behind the back strand, brighter
           ahead, and thinned right at the X so the crossing stays crisp like woven silk. */
        float depthGain = mix(1.0, mix(0.50, 1.12, smoothstep(-0.45, 0.45, spine.z)), uListen);
        depthGain *= mix(1.0, 0.60, uListen * (1.0 - smoothstep(0.10, 0.60, length(spine.xy))));

        /* === 4. Centered #brainWin Transformation and Dissolve Behind Glass === */
        float bmRaw = clamp((uBrainMorph / 0.76) * 1.26 - sd1 * 0.26, 0.0, 1.0);
        float bm = bmRaw * bmRaw * (3.0 - 2.0 * bmRaw);
        vec3 cardPos = brainCardTarget(ang0 / 6.2831853, sd1, sd2, uBrainRect, uTime);
        float flight = sin(bm * 3.14159265);
        vec3 swirl = vec3(sin(sd1 * 14.0 + uTime * 2.0) * 0.18, cos(sd2 * 14.0 - uTime * 1.8) * 0.15, 0.14) * flight;
        vec3 finalPos = mix(corePos, cardPos, bm) + swirl;

        vec4 mv = modelViewMatrix * vec4(finalPos, 1.0);
        gl_Position = projectionMatrix * mv;

        float glint = clamp(glint6 * 1.35 + glint3 * 1.15, 0.0, 1.0) * (1.0 - max(uListen, uSpeak));
        float huePhase = fract((ang - 2.45) / 6.2831853 + s * 0.07 - uPhase * 0.03);
        float highlight = waveRing * 0.30 + glint;
        vec3 cRing = haloColor(huePhase, 0.25 + s * 0.75, highlight);
        vec3 cWave = haloColor(0.5 - xNorm * 0.36, 0.25 + s * 0.75, highlight);
        /* Blend colors, not wrapped hue coordinates, so the palette seam stays closed. */
        vec3 cCore = mix(cRing, cWave, uSpeak);
        vec3 cGlass = auroraStop(0.5 - 0.38 * (cardPos.x / max(uBrainRect.z, 0.1)));
        vC = mix(cCore, mix(cGlass, vec3(0.90, 0.95, 1.00), 0.45), bm * 0.85);

        float baseFalloff = pow(1.0 - s, 1.48);
        float shimmer = 0.74 + 0.26 * sin(uTime * (1.6 + sd1 * 3.0) + sd2 * 40.0);
        float visMorph = mix(visCirc, smoothstep(0.98, 0.10, s), max(uListen, uSpeak));
        float speakSlenderDim = mix(1.0, 0.12 * smoothstep(0.0, 0.18, 1.0 - abs(xNorm)), uSpeak);
        float vanishBehindGlass = smoothstep(0.98, 0.60, uBrainMorph);

        vA = (visMorph * (0.14 + 0.48 * baseFalloff + 0.22 * waveRing * (1.0 - max(uListen, uSpeak))) + glint * 0.75)
             * shimmer * (0.88 + 0.30 * uAudio) * speakSlenderDim * (1.0 + 0.75 * flight) * vanishBehindGlass * uFade * depthGain;
        gl_PointSize = (1.24 + 0.86 * (1.0 - s * 0.5) * (1.0 - 0.35 * uSpeak) + 0.70 * glint + 0.60 * flight) * uPixel * (6.8 / -mv.z);
      }
    `,
    fragmentShader: DOT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const haloPts = new THREE.Points(haloGeo, haloMat);
  haloPts.frustumCulled = false;
  haloPts.renderOrder = 911;
  grp.add(haloPts);

  /* ---- 3. Equatorial Morse Horizon Dots (`y = 0` left & right, also collapses cleanly when #brainWin opens) ---- */
  const horPos = [];
  const horMeta = [];
  {
    const groups = [-4.65, -4.15, -3.55, -3.05, -2.58, -2.16, 2.16, 2.58, 3.05, 3.55, 4.15, 4.65];
    groups.forEach(gx => {
      const cnt = 1 + Math.floor(rng() * 3);
      for (let c = 0; c < cnt; c++) {
        const x = gx + c * 0.065 * Math.sign(gx);
        horPos.push(x, 0, 0.03);
        horMeta.push(rng(), gx < 0 ? 1 : 0);
      }
    });
  }
  const horGeo = new THREE.BufferGeometry();
  horGeo.setAttribute('position', new THREE.Float32BufferAttribute(horPos, 3));
  horGeo.setAttribute('aH', new THREE.Float32BufferAttribute(horMeta, 2));
  const horMat = new THREE.ShaderMaterial({
    uniforms: HU,
    vertexShader: `
      uniform float uTime, uAudio, uBrainMorph, uPixel, uFade, uZoom;
      uniform vec4 uBrainRect;
      attribute vec2 aH;
      varying vec3 vC;
      varying float vA;
      void main() {
        float bm = smoothstep(0.0, 0.74, uBrainMorph);
        vec3 targetEdge = vec3(uBrainRect.x + sign(position.x) * uBrainRect.z, uBrainRect.y + (aH.x - 0.5) * 1.6 * uBrainRect.w, 0.02);
        vec3 p = mix(position, targetEdge, bm);
        vec4 mv = modelViewMatrix * vec4(p, 1.0);
        gl_Position = projectionMatrix * mv;
        float dist = abs(position.x);
        float pulse = 0.62 + 0.38 * sin(uTime * 2.1 - dist * 1.5 + aH.x * 10.0);
        vec3 warm = vec3(0.98, 0.74, 0.42);
        vec3 cool = vec3(0.76, 0.90, 1.00);
        vC = mix(cool, warm, aH.y * 0.85);
        float vanish = smoothstep(0.98, 0.60, uBrainMorph);
        vA = (0.30 + 0.44 * pulse) * smoothstep(5.1, 1.9, dist) * (0.9 + 0.35 * uAudio) * vanish * uFade;
        gl_PointSize = (2.0 + aH.x * 1.3) * uPixel * (6.8 / -mv.z) * uZoom;
      }
    `,
    fragmentShader: DOT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const horPts = new THREE.Points(horGeo, horMat);
  horPts.frustumCulled = false;
  horPts.renderOrder = 913;
  grp.add(horPts);

  /* ---- 4. Center `• • • •   HI  JARVIS   • • • •` Typography Overlay ---- */
  let centerEl = document.getElementById('haloCenterMark');
  if (!centerEl) {
    centerEl = document.createElement('div');
    centerEl.id = 'haloCenterMark';
    document.body.appendChild(centerEl);
  }
  centerEl.innerHTML = '<span class="dots">• • • •</span><span class="word" id="haloWord">HI&nbsp;&nbsp;JARVIS</span><span class="dots">• • • •</span>';
  centerEl.hidden = false;
  const wordEl = centerEl.querySelector('#haloWord');

  /* Wheel zoom only (no 3D drag-flip so inner & outer particles stay 100% concentric & unified!) */
  let zoom = 1, zoomGoal = 1;
  const onWheel = (e) => {
    if (typeof machLive === 'function' && machLive()) return;
    if (window.BW && window.BW.open) return;
    e.preventDefault();
    zoomGoal = Math.min(1.65, Math.max(0.72, zoomGoal * Math.exp(-e.deltaY * 0.0012)));
  };
  const onDbl = () => { zoomGoal = 1; };
  /* Clicking backdrop outside centered #brainWin closes #brainWin so particles morph right back to center! */
  const onStageDown = (e) => {
    if (window.BW && window.BW.open && typeof brainClose === 'function') {
      if (!e.target.closest('#brainWin') && !e.target.closest('#btnBrain')) {
        brainClose();
      }
    }
  };
  canvas.addEventListener('wheel', onWheel, { passive: false });
  canvas.addEventListener('dblclick', onDbl);
  document.addEventListener('pointerdown', onStageDown);

  let micLevel = 0;
  const onMsg = (m) => {
    const e = skEvent(m);
    if (e && e.k === 'level') micLevel = Math.max(micLevel, e.v);
  };

  let t = 0, phase = 0, flowPhase = 0, fade = 0, audioEnv = 0;
  let listenM = 0, speakM = 0, thinkM = 0, brainM = 0, sleepM = 0;
  let bLow = 0, bMid = 0, bHigh = 0;

  return {
    msg: onMsg,
    frame(dt) {
      dt = Math.min(dt, 0.08);
      const st = typeof state === 'string' ? state : 'idle';
      const vib = st === 'speaking' ? U.uVib.value : 0;
      const webRec = document.body.classList.contains('web-rec');
      const bands = window.hudGetVoiceBands ? window.hudGetVoiceBands() : { low: 0, mid: 0, high: 0, mic: 0 };

      t += dt;
      fade = Math.min(1, fade + dt / 0.7);
      micLevel *= Math.pow(0.12, dt);
      /* Neutralize global drag spin so nothing twists sideways */
      rotV.x = 0;
      rotV.y = 0;

      const isListening = (st === 'listening' || webRec) && st !== 'speaking';
      const isThinking = st === 'thinking';
      const isSpeaking = st === 'speaking';
      const brainOpenNow = !!(window.BW && window.BW.open);
      const isSleeping = document.body.classList.contains('voice-sleep') && !isListening && !isThinking && !isSpeaking && !brainOpenNow;

      listenM = skEase(listenM, (isListening || isThinking) ? 1 : 0, 0.012, dt);
      speakM = skEase(speakM, isSpeaking ? 1 : 0, 0.008, dt);
      thinkM = skEase(thinkM, isThinking ? 1 : 0, 0.04, dt);
      sleepM = skEase(sleepM, isSleeping ? 1 : 0, 0.04, dt);

      const sylEnv = Math.pow(0.5 + 0.5 * Math.sin(t * 5.2) * Math.cos(t * 2.1), 1.4);
      const procLow = isSpeaking ? (0.16 + 0.54 * Math.max(vib, sylEnv)) : 0;
      const procMid = isSpeaking ? (0.12 + 0.44 * Math.abs(Math.sin(t * 6.8)) * (0.4 + 0.6 * sylEnv)) : 0;
      const procHigh = isSpeaking ? (0.08 + 0.28 * Math.abs(Math.cos(t * 11.9))) : 0;
      bLow = skEase(bLow, Math.max(bands.low, procLow), 0.015, dt);
      bMid = skEase(bMid, Math.max(bands.mid, procMid), 0.015, dt);
      bHigh = skEase(bHigh, Math.max(bands.high, procHigh), 0.015, dt);

      const liveMic = Math.max(micLevel, bands.mic || 0, webRec ? 0.38 : 0);
      const rawAudio = isSpeaking ? Math.max(0.20, bLow * 0.85 + bMid * 0.35, vib * 0.85) : isListening ? Math.max(0.18, liveMic) : liveMic * 0.35;
      audioEnv = skEase(audioEnv, rawAudio, 0.03, dt);

      const awakeSpeed = isThinking ? 0.94 : isSpeaking ? 0.52 : isListening ? 0.50 : 0.24;
      const targetSpeed = awakeSpeed * (1 - 0.65 * sleepM);
      phase += dt * targetSpeed;
      /* Integrate speed changes: scaling the accumulated phase by a changing morph
         weight makes long-running sessions jump. Every layer uses this same phase. */
      const flowSpeed = 0.11 + (0.47 + 0.52 * thinkM) * listenM;
      flowPhase = (flowPhase + dt * targetSpeed * flowSpeed) % TAU;

      /* Track centered #brainWin state & exact world-space rectangle (smooth 0.68s open/close choreography) */
      if (brainOpenNow) {
        brainM = Math.min(1, brainM + dt / 0.68);
      } else {
        brainM = Math.max(0, brainM - dt / 0.68);
      }

      const vw = Math.max(1, innerWidth);
      const vh = Math.max(1, innerHeight);
      const halfHWorld = Math.tan((camera.fov * Math.PI) / 360) * camera.position.z;
      const halfWWorld = halfHWorld * (vw / vh);
      const targetPxW = Math.min(680, vw - 36);
      const targetPxH = Math.min(vh * 0.74, 640);
      HU.uBrainRect.value.set(
        camera.position.x,
        camera.position.y,
        (targetPxW * 0.5 / vw) * (halfWWorld * 2),
        (targetPxH * 0.5 / vh) * (halfHWorld * 2)
      );

      renderer.setClearColor(0x010203, 1);
      if (window.HUD_AMBIENT) {
        window.HUD_AMBIENT.forEach(o => { if (o) o.visible = false; });
      }
      orbits.visible = false;
      labelBox.style.opacity = '0';
      rainM.opacity = 0;
      rpM.opacity = 0;
      bloom.strength = (0.15 + audioEnv * 0.10) * (1 - brainM * 0.5);

      camera.position.x = skEase(camera.position.x, mouse.x * 0.06 * (1 - brainM), 0.08, dt);
      camera.position.y = skEase(camera.position.y, -mouse.y * 0.05 * (1 - brainM), 0.08, dt);
      camera.lookAt(0, 0, 0);

      zoom = skEase(zoom, zoomGoal, 0.05, dt);
      grp.position.set(0, 0, 0);
      grp.rotation.set(0, 0, 0);

      const gain = U.uGain.value;
      HU.uTime.value = t;
      HU.uPhase.value = phase;
      HU.uFlowPhase.value = flowPhase;
      HU.uAudio.value = audioEnv;
      HU.uBandLow.value = bLow;
      HU.uBandMid.value = bMid;
      HU.uBandHigh.value = bHigh;
      const sleepDim = 1 - sleepM * (0.56 - 0.07 * Math.sin(t * 1.35));
      HU.uListen.value = listenM;
      HU.uSpeak.value = speakM;
      HU.uThink.value = thinkM;
      HU.uBrainMorph.value = brainM;
      HU.uFade.value = fade * gain * sleepDim;
      HU.uZoom.value = zoom * (1 - 0.055 * sleepM);

      cosmosGrp.visible = gain > 0.02;
      grp.visible = gain > 0.02 && brainM < 0.995;

      if (centerEl) {
        const hideCenter = gain < 0.5 || document.body.classList.contains('dormant') || document.body.classList.contains('demo');
        const shiftPx = Math.round(listenM * 96);
        centerEl.style.transform = `translate(-50%, calc(-50% + ${shiftPx}px))`;
        const visAlpha = Math.max(0, (0.88 - listenM * 0.16 - sleepM * 0.28) * (1 - speakM * 1.3) * (1 - brainM * 2.2)) * fade;
        centerEl.style.opacity = hideCenter ? '0' : String(visAlpha);
        if (wordEl && speakM < 0.5 && brainM < 0.4) {
          wordEl.innerHTML = isThinking
            ? 'THINKING'
            : isListening
              ? 'LISTENING'
              : sleepM > 0.55
                ? 'SLEEPING&nbsp;&middot;&nbsp;说「贾维斯」'
                : 'HI&nbsp;&nbsp;JARVIS';
        }
      }
    },
    dispose() {
      canvas.removeEventListener('wheel', onWheel);
      canvas.removeEventListener('dblclick', onDbl);
      document.removeEventListener('pointerdown', onStageDown);
      renderer.setClearColor(0x000000, 1);
      if (window.HUD_AMBIENT) {
        window.HUD_AMBIENT.forEach(o => { if (o) o.visible = true; });
      }
      if (centerEl) {
        centerEl.hidden = true;
        centerEl.style.transform = 'translate(-50%, -50%)';
      }
      scene.remove(cosmosGrp);
      scene.remove(grp);
      [starGeo, ribGeo, haloGeo, horGeo].forEach(g => g.dispose());
      [starMat, ribMat, haloMat, horMat].forEach(m => m.dispose());
    },
  };
};
/* core:halo>> */
