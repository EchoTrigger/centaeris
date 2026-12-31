export interface ComputeLimits {
  cpuMillis: number;
  memoryBytes: number;
  pidsLimit: number;
  workspaceBytes: number;
}
export interface LocalBackend {
  start(signal: AbortSignal): Promise<void>;
  put(name: string, data: Uint8Array): Promise<void>;
  get(name: string): Promise<Uint8Array>;
  list(): Promise<string[]>;
  exec(command: string, signal: AbortSignal, onOutput?: () => void): Promise<{ stdout: string; stderr: string; exitCode: number }>;
  close(): Promise<void>;
}
