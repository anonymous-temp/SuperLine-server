export { CameraFlight, ClickGesture, ScreenPicker } from '../interaction.js';

export class FrameRate {
  constructor(time) {
    this.since = time;
    this.frames = 0;
  }

  tick(time) {
    this.frames += 1;
    const elapsed = time - this.since;
    if (elapsed < 1000) return null;
    const fps = Math.round(this.frames * 1000 / elapsed);
    this.since = time;
    this.frames = 0;
    return fps;
  }
}
