export type FrameSample = { fps: number; latencyMs: number | null };

// One meter per stream. Both timestamps come from the browser's performance clock.
export class MirrorFrameMeter {
  private since: number | null = null;
  private frames = 0;
  private timedFrames = 0;
  private totalLatency = 0;

  drawn(receivedAt: number | null, drawnAt: number) {
    this.since ??= drawnAt;
    this.frames++;
    if (receivedAt !== null && receivedAt <= drawnAt) {
      this.timedFrames++;
      this.totalLatency += drawnAt - receivedAt;
    }
  }

  sample(now: number): FrameSample | null {
    if (this.since === null || now <= this.since) return null;
    const sample = {
      fps: this.frames * 1000 / (now - this.since),
      latencyMs: this.timedFrames ? this.totalLatency / this.timedFrames : null,
    };
    this.since = now;
    this.frames = 0;
    this.timedFrames = 0;
    this.totalLatency = 0;
    return sample;
  }
}
