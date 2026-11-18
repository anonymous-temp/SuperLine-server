import { Matrix4, Vector3, Spherical, MathUtils } from '../../vendor/three/three.module.min.js';

const FLIGHT_MS = 1500;
const PICK_RADIUS = 5;
const CELL_SIZE = 16;

export function pickTrial(stars, camera, width, height, x, y) {
  const projected = new Vector3();
  let star = null;
  let distance = 12 ** 2;
  let depth = Infinity;
  for (const trial of stars) {
    projected.fromArray(trial.pos).project(camera);
    if (Math.abs(projected.z) >= 1 || Math.abs(projected.x) > 1 || Math.abs(projected.y) > 1) continue;
    const d = ((projected.x + 1) * width / 2 - x) ** 2 + ((1 - projected.y) * height / 2 - y) ** 2;
    if (d < distance || (d === distance && projected.z < depth)) {
      star = trial;
      distance = d;
      depth = projected.z;
    }
  }
  return star;
}

export class CameraFlight {
  constructor(position, target) {
    this.position = position;
    this.target = target;
    this.startPosition = new Vector3();
    this.startTarget = new Vector3();
    this.startOrbit = new Spherical();
    this.endOrbit = new Spherical();
    this.offset = new Vector3();
  }

  start(destination, time) {
    this.startPosition.copy(this.position);
    this.startTarget.copy(this.target);
    this.destination = destination;
    this.startedAt = time;
  }

  update(time) {
    const progress = MathUtils.clamp((time - this.startedAt) / FLIGHT_MS, 0, 1);
    const eased = progress ** 3 * (progress * (6 * progress - 15) + 10);
    this.target.lerpVectors(this.startTarget, this.destination.target, eased);
    if (progress === 0 || progress === 1) {
      this.position.copy(progress === 0 ? this.startPosition : this.destination.position);
      return progress;
    }

    const from = this.startOrbit.setFromVector3(this.offset.subVectors(this.startPosition, this.startTarget));
    const to = this.endOrbit.setFromVector3(
      this.offset.subVectors(this.destination.position, this.destination.target)
    );
    const turn = MathUtils.euclideanModulo(to.theta - from.theta + Math.PI, 2 * Math.PI) - Math.PI;
    this.offset.setFromSphericalCoords(
      MathUtils.lerp(from.radius, to.radius, eased),
      MathUtils.lerp(from.phi, to.phi, eased),
      from.theta + turn * eased,
    );
    this.position.copy(this.target).add(this.offset);
    return progress;
  }
}

export class ScreenPicker {
  constructor(positions) {
    this.positions = positions;
    const count = positions.length / 3;
    this.projected = new Float32Array(positions.length);
    this.next = new Int32Array(count);
    this.matrix = new Matrix4();
    this.valid = false;
  }

  invalidate() {
    this.valid = false;
  }

  rebuild(camera, worldMatrix, width, height) {
    this.width = width;
    this.height = height;
    this.columns = Math.ceil(width / CELL_SIZE);
    const cellCount = this.columns * Math.ceil(height / CELL_SIZE);
    if (this.heads?.length !== cellCount) this.heads = new Int32Array(cellCount);
    this.heads.fill(-1);

    const m = this.matrix.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse)
      .multiply(worldMatrix).elements;
    const { positions, projected, heads, next, columns } = this;
    const halfWidth = width / 2;
    const halfHeight = height / 2;
    for (let offset = 0; offset < positions.length; offset += 3) {
      const x = positions[offset];
      const y = positions[offset + 1];
      const z = positions[offset + 2];
      const w = m[3] * x + m[7] * y + m[11] * z + m[15];
      if (w < camera.near || w > camera.far) continue;
      const sx = halfWidth * (1 + (m[0] * x + m[4] * y + m[8] * z + m[12]) / w);
      const sy = halfHeight * (1 - (m[1] * x + m[5] * y + m[9] * z + m[13]) / w);
      if (sx < 0 || sx >= width || sy < 0 || sy >= height) continue;

      projected[offset] = sx;
      projected[offset + 1] = sy;
      projected[offset + 2] = w;
      const cell = Math.floor(sy / CELL_SIZE) * columns + Math.floor(sx / CELL_SIZE);
      const index = offset / 3;
      next[index] = heads[cell];
      heads[cell] = index;
    }
    this.valid = true;
  }

  pick(x, y) {
    if (!this.valid || x < 0 || x >= this.width || y < 0 || y >= this.height) return -1;
    const firstColumn = Math.floor(Math.max(0, x - PICK_RADIUS) / CELL_SIZE);
    const lastColumn = Math.min(this.columns - 1, Math.floor((x + PICK_RADIUS) / CELL_SIZE));
    const firstRow = Math.floor(Math.max(0, y - PICK_RADIUS) / CELL_SIZE);
    const lastRow = Math.min(Math.floor((this.heads.length - 1) / this.columns),
      Math.floor((y + PICK_RADIUS) / CELL_SIZE));
    let best = -1;
    let bestDistance = PICK_RADIUS ** 2;
    let bestDepth = Infinity;
    for (let row = firstRow; row <= lastRow; row += 1) {
      for (let col = firstColumn; col <= lastColumn; col += 1) {
        for (let index = this.heads[row * this.columns + col]; index !== -1; index = this.next[index]) {
          const offset = index * 3;
          const distance = (x - this.projected[offset]) ** 2 + (y - this.projected[offset + 1]) ** 2;
          const depth = this.projected[offset + 2];
          if (distance < bestDistance || (distance === bestDistance && depth < bestDepth)) {
            best = index;
            bestDistance = distance;
            bestDepth = depth;
          }
        }
      }
    }
    return best;
  }
}

export class ClickGesture {
  start(id, x, y) {
    if (this.active) {
      this.active.dragged = true;
      return;
    }
    this.active = { id, x, y, dragged: false };
  }

  move(id, x, y) {
    const active = this.active;
    if (active?.id === id && (x - active.x) ** 2 + (y - active.y) ** 2 > 36) {
      active.dragged = true;
    }
  }

  end(id, x, y) {
    if (this.active?.id !== id) return false;
    this.move(id, x, y);
    const isClick = !this.active.dragged;
    this.active = null;
    return isClick;
  }

  cancel() {
    this.active = null;
  }
}
