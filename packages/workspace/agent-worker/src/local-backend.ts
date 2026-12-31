import { z } from 'zod';

export const workspace = '/tmp/workspace';
export const resources = z.strictObject({
  cpuMillis: z.int().positive(), memoryBytes: z.int().positive(),
  pidsLimit: z.int().positive(), workspaceBytes: z.int().positive(),
});
export type ComputeLimits = z.infer<typeof resources>;

export interface LocalBackend {
  start(signal: AbortSignal): Promise<void>;
  put(name: string, data: Uint8Array): Promise<void>;
  get(name: string): Promise<Uint8Array>;
  list(): Promise<string[]>;
  exec(command: string, signal: AbortSignal, onOutput?: () => void): Promise<{ stdout: string; stderr: string; exitCode: number }>;
  close(): Promise<void>;
}
