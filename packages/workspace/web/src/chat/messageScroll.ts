type Geometry = { height: number; contentEnd: number; scrollTop: number };
type Port = {
  measure(): Geometry | null;
  scrollTo(value: number): void;
  requestFrame(callback: (time: number) => void): number;
  cancelFrame(id: number): void;
  reducedMotion(): boolean;
  onFollowingChange(value: boolean): void;
};

// Follow visible content only. A temporary spacer protecting a reading
// position during disclosure changes is never part of the conversation.
function bottom(g: Geometry) {
  return Math.max(0, g.contentEnd - g.height);
}

export function createMessageScroll(port: Port) {
  let following = true;
  let frame: number | null = null;
  const cancel = () => {
    if (frame !== null) port.cancelFrame(frame);
    frame = null;
  };
  const setFollowing = (value: boolean) => {
    cancel();
    following = value;
    port.onFollowingChange(value);
  };
  const update = () => {
    if (!following || frame !== null) return;
    const g = port.measure();
    if (g) port.scrollTo(bottom(g));
  };
  return {
    update,
    followSend() {
      setFollowing(true);
      const initial = port.measure();
      if (!initial) return;
      const start = initial.scrollTop;
      if (port.reducedMotion() || bottom(initial) <= start + 2) {
        port.scrollTo(bottom(initial));
        return;
      }
      let began: number | null = null;
      const tick = (time: number) => {
        frame = null;
        const g = port.measure();
        if (!g) return;
        began ??= time;
        const progress = Math.min(1, (time - began) / 320);
        const end = bottom(g);
        port.scrollTo(Math.min(end, start + (end - start) * (1 - (1 - progress) ** 3)));
        if (progress < 1 && end > start) frame = port.requestFrame(tick);
      };
      frame = port.requestFrame(tick);
    },
    pause() { setFollowing(false); },
    userScroll() {
      const g = port.measure();
      if (!g) return;
      setFollowing(Math.abs(bottom(g) - g.scrollTop) <= 2);
      update();
    },
    jump() { setFollowing(true); update(); },
    reset() { setFollowing(true); },
    dispose: cancel,
  };
}
