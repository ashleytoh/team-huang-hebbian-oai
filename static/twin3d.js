/**
 * Dual-tier 3D Digital Twin for the Main Frame:
 * - Primary: Three.js URDF kinematic twin loading live STL meshes from /api/robots/{id}/model/{arm}/...
 * - Instant Fallback: Built-in interactive 3D Canvas kinematic renderer using RUA model_points
 */

function deg2rad(d) {
  return (d * Math.PI) / 180;
}

class KinematicCanvasTwin {
  constructor(host, onRendererBadge) {
    this.host = host;
    this.canvas = document.createElement("canvas");
    this.host.innerHTML = "";
    this.host.appendChild(this.canvas);
    this.ctx = this.canvas.getContext("2d");
    this.yaw = 0.72;
    this.pitch = 0.42;
    this.zoom = 1.0;
    this.state = null;
    this.armName = null;
    this.previewPoints = null;
    this.cartesianTarget = null;
    this.dragging = false;
    this.lastX = 0;
    this.lastY = 0;

    onRendererBadge?.("3D Kinematic Canvas");

    this._onResize = () => {
      if (this._resizeRaf) cancelAnimationFrame(this._resizeRaf);
      this._resizeRaf = requestAnimationFrame(() => this.render());
    };
    this._ro = new ResizeObserver(this._onResize);
    this._ro.observe(this.host);

    this.canvas.addEventListener("pointerdown", (e) => {
      this.dragging = true;
      this.lastX = e.clientX;
      this.lastY = e.clientY;
      this.canvas.setPointerCapture(e.pointerId);
    });
    this.canvas.addEventListener("pointermove", (e) => {
      if (!this.dragging) return;
      this.yaw += (e.clientX - this.lastX) * 0.01;
      this.pitch = Math.max(-1.4, Math.min(1.4, this.pitch + (e.clientY - this.lastY) * 0.01));
      this.lastX = e.clientX;
      this.lastY = e.clientY;
      this.render();
    });
    this.canvas.addEventListener("pointerup", () => {
      this.dragging = false;
    });
    this.canvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        this.zoom = Math.max(0.5, Math.min(2.6, this.zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
        this.render();
      },
      { passive: false },
    );
  }

  resetCamera() {
    this.yaw = 0.72;
    this.pitch = 0.42;
    this.zoom = 1.0;
    this.render();
  }

  update(payload) {
    this.state = payload.state || this.state;
    this.armName = payload.armName || this.armName;
    if ("previewPoints" in payload) this.previewPoints = payload.previewPoints;
    if ("cartesianTarget" in payload) this.cartesianTarget = payload.cartesianTarget;
    this.render();
  }

  project(pt, w, h) {
    // RUA world: +X forward, +Y left, +Z up
    const [wx, wy, wz] = pt;
    const cy = Math.cos(this.yaw);
    const sy = Math.sin(this.yaw);
    const cp = Math.cos(this.pitch);
    const sp = Math.sin(this.pitch);

    const x1 = wx * cy - wy * sy;
    const y1 = wx * sy + wy * cy;
    const z1 = wz - 0.12;

    const y2 = y1 * cp - z1 * sp;
    const z2 = y1 * sp + z1 * cp;

    const scale = Math.min(w, h) * 1.65 * this.zoom;
    const depth = Math.max(0.35, 1.2 + y2);
    return [w * 0.5 + (x1 * scale) / depth, h * 0.54 - (z2 * scale) / depth, depth];
  }

  render() {
    if (!this.ctx) return;
    const rect = this.host.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(200, Math.floor(rect.width));
    const h = Math.max(160, Math.floor(rect.height));
    if (this.canvas.width !== w * dpr || this.canvas.height !== h * dpr) {
      this.canvas.width = w * dpr;
      this.canvas.height = h * dpr;
    }
    const ctx = this.ctx;
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    // Table surface grid (Z = 0)
    ctx.strokeStyle = "rgba(255, 255, 255, 0.06)";
    ctx.lineWidth = 1;
    for (let i = -3; i <= 3; i++) {
      const v = i * 0.1;
      const a = this.project([v, -0.3, 0], w, h);
      const b = this.project([v, 0.3, 0], w, h);
      ctx.beginPath();
      ctx.moveTo(a[0], a[1]);
      ctx.lineTo(b[0], b[1]);
      ctx.stroke();

      const c = this.project([-0.3, v, 0], w, h);
      const d = this.project([0.3, v, 0], w, h);
      ctx.beginPath();
      ctx.moveTo(c[0], c[1]);
      ctx.lineTo(d[0], d[1]);
      ctx.stroke();
    }

    // World axes at origin
    const o = this.project([0, 0, 0], w, h);
    const axes = [
      [[0.09, 0, 0], "#ef4444", "X"],
      [[0, 0.09, 0], "#34d399", "Y"],
      [[0, 0, 0.09], "#4285f4", "Z"],
    ];
    for (const [vec, col, lbl] of axes) {
      const p = this.project(vec, w, h);
      ctx.strokeStyle = col;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(o[0], o[1]);
      ctx.lineTo(p[0], p[1]);
      ctx.stroke();
      ctx.fillStyle = col;
      ctx.font = "11px monospace";
      ctx.fillText(lbl, p[0] + 4, p[1] - 2);
    }

    const arm = this.state?.arms?.find((a) => a.arm === this.armName) || this.state?.arms?.[0];
    const pts = arm?.tool?.model_points;
    if (Array.isArray(pts) && pts.length > 1) {
      this._drawChain(ctx, pts, "#fbbf24", 5, w, h);
    }
    if (Array.isArray(this.previewPoints) && this.previewPoints.length > 1) {
      this._drawChain(ctx, this.previewPoints, "rgba(34, 211, 238, 0.78)", 4, w, h, true);
    }
    if (Array.isArray(this.cartesianTarget)) {
      const tp = this.project(this.cartesianTarget, w, h);
      ctx.strokeStyle = "#22d3ee";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(tp[0], tp[1], 7, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }

  _drawChain(ctx, pts, color, width, w, h, dashed = false) {
    const projected = pts.map((p) => this.project(p, w, h));
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    if (dashed) ctx.setLineDash([6, 4]);
    ctx.beginPath();
    projected.forEach((p, idx) => {
      if (idx === 0) ctx.moveTo(p[0], p[1]);
      else ctx.lineTo(p[0], p[1]);
    });
    ctx.stroke();
    ctx.setLineDash([]);
    projected.forEach((p, idx) => {
      ctx.fillStyle = idx === projected.length - 1 ? "#38bdf8" : "#e6edf7";
      ctx.beginPath();
      ctx.arc(p[0], p[1], idx === projected.length - 1 ? 5 : 4, 0, Math.PI * 2);
      ctx.fill();
    });
    ctx.restore();
  }

  dispose() {
    this._ro.disconnect();
  }
}

export class RobotTwinController {
  constructor(host, { onRendererBadge } = {}) {
    this.host = host;
    this.onRendererBadge = onRendererBadge || (() => {});
    this.fallback = new KinematicCanvasTwin(host, this.onRendererBadge);
    this.threeReady = false;
    this.threeModeFailed = false;
    this.loadedKey = null;
    this.latestPayload = {};
    this._initThreePromise = null;
  }

  async ensureArmModel(robotId, armName, urdfMeta) {
    if (!robotId || !armName || !urdfMeta || this.threeModeFailed) return;
    const key = `${robotId}::${armName}`;
    if (this.loadedKey === key && this.threeReady) return;

    if (!this._initThreePromise) {
      this._initThreePromise = this._bootstrapThree();
    }
    const mods = await this._initThreePromise;
    if (!mods) return;

    try {
      await this._buildThreeScene(mods, robotId, armName, urdfMeta);
      this.loadedKey = key;
      this.threeReady = true;
      this.onRendererBadge("URDF Twin");
      this.update(this.latestPayload);
    } catch (err) {
      console.warn("Three.js URDF load failed, staying on Kinematic Canvas:", err);
      this.threeModeFailed = true;
    }
  }

  async _bootstrapThree() {
    try {
      const [THREE, { OrbitControls }, { STLLoader }] = await Promise.all([
        import("three"),
        import("three/addons/controls/OrbitControls.js"),
        import("three/addons/loaders/STLLoader.js"),
      ]);
      return { THREE, OrbitControls, STLLoader };
    } catch (err) {
      console.warn("Three.js CDN unavailable, using built-in 3D Kinematic Canvas:", err);
      this.threeModeFailed = true;
      return null;
    }
  }

  async _buildThreeScene({ THREE, OrbitControls, STLLoader }, robotId, armName, urdfMeta) {
    // Dispose prior renderer if switching arms
    if (this._cleanupThree) this._cleanupThree();

    const container = document.createElement("div");
    container.style.width = "100%";
    container.style.height = "100%";

    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x08090c);

    // RUA world is Z-up
    const camera = new THREE.PerspectiveCamera(42, 1, 0.01, 20);
    camera.up.set(0, 0, 1);
    camera.position.set(0.55, -0.45, 0.42);

    const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    container.appendChild(renderer.domElement);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.target.set(0.12, 0.0, 0.14);
    controls.update();

    // Studio Lighting (clean obsidian industrial contrast)
    scene.add(new THREE.AmbientLight(0xffffff, 0.72));
    const keyLight = new THREE.DirectionalLight(0xffffff, 1.35);
    keyLight.position.set(1.2, -0.8, 1.8);
    scene.add(keyLight);
    const rimLight = new THREE.DirectionalLight(0x4285f4, 0.55);
    rimLight.position.set(-1.0, 1.2, 0.7);
    scene.add(rimLight);

    // Minimalist hairline surface grid
    const grid = new THREE.GridHelper(0.9, 18, 0x262a36, 0x13161e);
    grid.rotation.x = Math.PI / 2;
    scene.add(grid);

    const axes = new THREE.AxesHelper(0.11);
    scene.add(axes);

    // Subtle surface guard plane indicator
    const guardGeom = new THREE.PlaneGeometry(0.9, 0.9);
    const guardMat = new THREE.MeshBasicMaterial({
      color: 0x4285f4,
      transparent: true,
      opacity: 0.035,
      side: THREE.DoubleSide,
      depthWrite: false,
    });
    const guardMesh = new THREE.Mesh(guardGeom, guardMat);
    guardMesh.position.z = -0.01;
    scene.add(guardMesh);

    // Load all STL meshes once
    const stlLoader = new STLLoader();
    const meshNames = urdfMeta.meshes || [];
    const geometries = new Map();
    await Promise.all(
      meshNames.map(async (meshFile) => {
        const url = `/api/robots/${encodeURIComponent(robotId)}/model/${encodeURIComponent(armName)}/${meshFile
          .split("/")
          .map(encodeURIComponent)
          .join("/")}`;
        const buf = await fetch(url).then((r) => {
          if (!r.ok) throw new Error(`HTTP ${r.status} for ${meshFile}`);
          return r.arrayBuffer();
        });
        geometries.set(meshFile, stlLoader.parse(buf));
      }),
    );

    const buildRobotRig = (mode) => {
      const root = new THREE.Group();
      const linkGroups = new Map();
      const jointPivots = new Map();

      const getLinkGroup = (name) => {
        if (!linkGroups.has(name)) {
          const g = new THREE.Group();
          g.name = name;
          linkGroups.set(name, g);
        }
        return linkGroups.get(name);
      };

      for (const [lname, visuals] of Object.entries(urdfMeta.links || {})) {
        const lg = getLinkGroup(lname);
        for (const vis of visuals) {
          let geom = null;
          if (vis.mesh && geometries.has(vis.mesh)) {
            geom = geometries.get(vis.mesh);
          } else if (vis.box_size) {
            geom = new THREE.BoxGeometry(vis.box_size[0], vis.box_size[1], vis.box_size[2]);
          }
          if (!geom) continue;

          // Refined matte industrial robotics finish (alabaster/titanium links + charcoal servos)
          let color = 0xd2d7e0;
          if (vis.material === "sts3215") {
            color = 0x1d212b;
          } else if (lname.includes("camera")) {
            color = 0x4285f4;
          } else if (lname.includes("finger") || lname.includes("gripper")) {
            color = 0xe5e9f0;
          }
          let mat;
          if (mode === "measured") {
            mat = new THREE.MeshStandardMaterial({
              color,
              roughness: 0.42,
              metalness: 0.16,
            });
          } else if (mode === "commanded") {
            mat = new THREE.MeshStandardMaterial({
              color: 0xa78bfa,
              transparent: true,
              opacity: 0.24,
              depthWrite: false,
            });
          } else {
            mat = new THREE.MeshStandardMaterial({
              color: 0x4285f4,
              transparent: true,
              opacity: 0.34,
              depthWrite: false,
            });
          }

          const mesh = new THREE.Mesh(geom, mat);
          const [vx, vy, vz] = vis.origin_xyz || [0, 0, 0];
          const [vr, vp, vyaw] = vis.origin_rpy || [0, 0, 0];
          mesh.position.set(vx, vy, vz);
          mesh.rotation.set(vr, vp, vyaw, "ZYX");
          lg.add(mesh);
        }
      }

      const childLinks = new Set();
      for (const j of Object.values(urdfMeta.joints || {})) {
        if (!j.parent || !j.child) continue;
        childLinks.add(j.child);
        const parentGroup = getLinkGroup(j.parent);
        const childGroup = getLinkGroup(j.child);

        const originFrame = new THREE.Group();
        const [ox, oy, oz] = j.origin_xyz || [0, 0, 0];
        const [or, op, oyaw] = j.origin_rpy || [0, 0, 0];
        originFrame.position.set(ox, oy, oz);
        originFrame.rotation.set(or, op, oyaw, "ZYX");

        const axisPivot = new THREE.Group();
        originFrame.add(axisPivot);
        axisPivot.add(childGroup);
        parentGroup.add(originFrame);

        if (j.type !== "fixed") {
          const ax = j.axis || [0, 0, 1];
          jointPivots.set(j.name, {
            pivot: axisPivot,
            axis: new THREE.Vector3(ax[0], ax[1], ax[2]).normalize(),
            lower: j.lower_rad,
            upper: j.upper_rad,
          });
        }
      }

      for (const [lname, lg] of linkGroups.entries()) {
        if (!childLinks.has(lname)) {
          root.add(lg);
        }
      }

      return { root, jointPivots };
    };

    const rigs = {
      measured: buildRobotRig("measured"),
      commanded: buildRobotRig("commanded"),
      target: buildRobotRig("target"),
    };
    rigs.commanded.root.visible = false;
    rigs.target.root.visible = false;
    scene.add(rigs.measured.root);
    scene.add(rigs.commanded.root);
    scene.add(rigs.target.root);

    // Cartesian target reticle
    const targetSphere = new THREE.Mesh(
      new THREE.SphereGeometry(0.011, 20, 20),
      new THREE.MeshBasicMaterial({ color: 0x22d3ee, wireframe: true }),
    );
    targetSphere.visible = false;
    scene.add(targetSphere);

    this.fallback.dispose();
    this.host.innerHTML = "";
    this.host.appendChild(container);

    const resize = () => {
      const rect = this.host.getBoundingClientRect();
      const w = Math.max(200, rect.width);
      const h = Math.max(160, rect.height);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
    };
    resize();
    let resizeRaf = 0;
    const ro = new ResizeObserver(() => {
      if (resizeRaf) cancelAnimationFrame(resizeRaf);
      resizeRaf = requestAnimationFrame(resize);
    });
    ro.observe(this.host);

    let rafId = 0;
    const animate = () => {
      rafId = requestAnimationFrame(animate);
      controls.update();
      renderer.render(scene, camera);
    };
    animate();

    this._threeCtx = {
      THREE,
      camera,
      controls,
      rigs,
      targetSphere,
      guardMesh,
    };

    this._cleanupThree = () => {
      cancelAnimationFrame(rafId);
      ro.disconnect();
      controls.dispose();
      renderer.dispose();
    };
  }

  resetCamera() {
    if (this.threeReady && this._threeCtx) {
      this._threeCtx.camera.position.set(0.55, -0.45, 0.42);
      this._threeCtx.controls.target.set(0.12, 0.0, 0.14);
      this._threeCtx.controls.update();
    } else {
      this.fallback.resetCamera();
    }
  }

  update(payload) {
    this.latestPayload = { ...this.latestPayload, ...payload };
    if (!this.threeReady || !this._threeCtx) {
      this.fallback.update(this.latestPayload);
      return;
    }

    const { rigs, targetSphere, guardMesh } = this._threeCtx;
    const { state, armName, targetJointsRad, targetGripper, previewJointsRad, cartesianTarget, showCommanded, showTarget } =
      this.latestPayload;

    const sg = state?.surface_guard;
    if (sg) {
      guardMesh.position.z = (sg.surface_height_meters ?? 0) - (sg.leeway_meters ?? 0.01);
    }

    const arm = state?.arms?.find((a) => a.arm === armName) || state?.arms?.[0];
    const jointNames = state?.joint_names || [];

    const applyRigPose = (rig, jointsRad, gripperOpening) => {
      if (!Array.isArray(jointsRad) || jointsRad.length !== jointNames.length) return false;
      jointNames.forEach((jname, idx) => {
        const entry = rig.jointPivots.get(jname);
        if (entry && Number.isFinite(jointsRad[idx])) {
          entry.pivot.setRotationFromAxisAngle(entry.axis, jointsRad[idx]);
        }
      });
      const grip = rig.jointPivots.get("gripper");
      if (grip && typeof gripperOpening === "number" && Number.isFinite(gripperOpening)) {
        const lo = Number.isFinite(grip.lower) ? grip.lower : 0;
        const hi = Number.isFinite(grip.upper) ? grip.upper : 1.5;
        const angle = lo + Math.max(0, Math.min(1, gripperOpening)) * (hi - lo);
        grip.pivot.setRotationFromAxisAngle(grip.axis, angle);
      }
      return true;
    };

    if (arm) {
      const basePos = arm.base_pose?.position_meters || [0, 0, 0];
      const baseYaw = arm.base_pose?.yaw_radians || 0;
      for (const rig of Object.values(rigs)) {
        rig.root.position.set(basePos[0], basePos[1], basePos[2]);
        rig.root.rotation.z = baseYaw;
      }

      rigs.measured.root.visible = applyRigPose(rigs.measured, arm.measured_joints, arm.gripper_opening ?? 0);
      rigs.commanded.root.visible =
        Boolean(showCommanded) && applyRigPose(rigs.commanded, arm.commanded_joints, arm.gripper_opening ?? 0);

      const ghostJoints = previewJointsRad || targetJointsRad;
      rigs.target.root.visible =
        Boolean(showTarget) &&
        Array.isArray(ghostJoints) &&
        applyRigPose(rigs.target, ghostJoints, targetGripper ?? arm.gripper_opening ?? 0);
    }

    if (Array.isArray(cartesianTarget)) {
      targetSphere.visible = true;
      targetSphere.position.set(cartesianTarget[0], cartesianTarget[1], cartesianTarget[2]);
    } else {
      targetSphere.visible = false;
    }
  }
}

export { deg2rad };
