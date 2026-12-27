export interface ClockStore {
  getSnapshot(): number;
  subscribe(listener: () => void): () => void;
  bump(): void;
}

// Tick counter bumped on the 5 s interval so relative ages re-render without extra timers.
export function createClockStore(): ClockStore {
  let seq = 0;
  const listeners = new Set<() => void>();

  return {
    getSnapshot() {
      return seq;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    bump() {
      seq += 1;
      for (const listener of Array.from(listeners)) {
        listener();
      }
    },
  };
}
