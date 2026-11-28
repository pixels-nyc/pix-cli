// ============================================================================
// PiX OS Nervous System — Persistent TypeScript Steering Socket Daemon
// ============================================================================
// Runs a persistent UNIX domain socket server on ~/.cache/pixos/steering.sock
// providing sub-5ms intelligent steering, Layer 1 JEV readback classification,
// and Layer 2 generative steering prompts without Node startup overhead.

import * as fs from 'node:fs';
import * as net from 'node:net';
import * as os from 'node:os';
import * as path from 'node:path';

import {
  steerAgentTurn,
  steerTerminalReadback,
  synthesizeSteeringPrompt,
  type AgentSteeringContext,
  type SteeringOptions,
} from './steering.ts';

export function getDefaultSocketPath(): string {
  if (process.env.PIXOS_STEERING_SOCKET) {
    return process.env.PIXOS_STEERING_SOCKET;
  }
  return path.join(os.homedir(), '.cache', 'pixos', 'steering.sock');
}

export interface DaemonRequest {
  id?: string | number;
  method: 'ping' | 'steer' | 'steer_readback' | 'steer_prompt' | 'stats';
  params?: Record<string, any>;
}

export interface DaemonResponse {
  id?: string | number;
  result?: any;
  error?: string | null;
  latency_ms?: number;
}

export class SteeringDaemon {
  private socketPath: string;
  private server: net.Server | null = null;
  private requestCount = 0;
  private startTime = Date.now();

  constructor(socketPath: string = getDefaultSocketPath()) {
    this.socketPath = socketPath;
  }

  public async start(): Promise<void> {
    const sockDir = path.dirname(this.socketPath);
    if (!fs.existsSync(sockDir)) {
      fs.mkdirSync(sockDir, { recursive: true, mode: 0o755 });
    }

    // Check if socket already exists
    if (fs.existsSync(this.socketPath)) {
      const isAlive = await this.probeExistingSocket(this.socketPath);
      if (isAlive) {
        throw new Error(`Steering daemon is already active on socket: ${this.socketPath}`);
      }
      try {
        fs.unlinkSync(this.socketPath);
      } catch {
        // ignore
      }
    }

    return new Promise((resolve, reject) => {
      this.server = net.createServer((socket) => this.handleClient(socket));

      this.server.on('error', (err) => {
        reject(err);
      });

      this.server.listen(this.socketPath, () => {
        try {
          fs.chmodSync(this.socketPath, 0o600);
        } catch {
          // ignore
        }
        resolve();
      });

      this.registerSignalHandlers();
    });
  }

  public stop(): Promise<void> {
    return new Promise((resolve) => {
      if (this.server) {
        this.server.close(() => {
          this.cleanupSocket();
          resolve();
        });
      } else {
        this.cleanupSocket();
        resolve();
      }
    });
  }

  private cleanupSocket(): void {
    try {
      if (fs.existsSync(this.socketPath)) {
        fs.unlinkSync(this.socketPath);
      }
    } catch {
      // ignore
    }
  }

  private registerSignalHandlers(): void {
    const cleanup = () => {
      this.cleanupSocket();
      process.exit(0);
    };

    process.once('SIGINT', cleanup);
    process.once('SIGTERM', cleanup);
    process.once('exit', () => {
      this.cleanupSocket();
    });
  }

  private probeExistingSocket(sockPath: string): Promise<boolean> {
    return new Promise((resolve) => {
      const client = net.createConnection(sockPath);
      client.setTimeout(250);
      client.on('connect', () => {
        client.destroy();
        resolve(true);
      });
      client.on('timeout', () => {
        client.destroy();
        resolve(false);
      });
      client.on('error', () => {
        client.destroy();
        resolve(false);
      });
    });
  }

  private handleClient(socket: net.Socket): void {
    let buffer = '';

    socket.on('data', async (chunk) => {
      buffer += chunk.toString('utf-8');
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const start = performance.now();
        this.requestCount++;

        let req: DaemonRequest;
        try {
          req = JSON.parse(trimmed) as DaemonRequest;
        } catch (err: any) {
          const errResp: DaemonResponse = {
            error: `Invalid JSON payload: ${err.message}`,
            latency_ms: performance.now() - start,
          };
          socket.write(JSON.stringify(errResp) + '\n');
          continue;
        }

        try {
          const result = await this.dispatch(req);
          const resp: DaemonResponse = {
            id: req.id,
            result,
            error: null,
            latency_ms: Math.round((performance.now() - start) * 100) / 100,
          };
          socket.write(JSON.stringify(resp) + '\n');
        } catch (err: any) {
          const resp: DaemonResponse = {
            id: req.id,
            error: err?.message || String(err),
            latency_ms: Math.round((performance.now() - start) * 100) / 100,
          };
          socket.write(JSON.stringify(resp) + '\n');
        }
      }
    });

    socket.on('error', () => {
      // Client disconnected or pipe broke
    });
  }

  private async dispatch(req: DaemonRequest): Promise<any> {
    const params = req.params || {};
    const ctx: AgentSteeringContext = params.context || params;
    const opts: SteeringOptions = params.options || {};

    switch (req.method) {
      case 'ping':
        return {
          status: 'ok',
          uptime_sec: Math.round(process.uptime()),
          pid: process.pid,
          requests_served: this.requestCount,
          version: '1.0.0',
        };

      case 'stats':
        return {
          status: 'ok',
          uptime_sec: Math.round(process.uptime()),
          pid: process.pid,
          requests_served: this.requestCount,
          socket: this.socketPath,
        };

      case 'steer':
        return await steerAgentTurn(ctx, opts);

      case 'steer_readback':
        return await steerTerminalReadback(ctx, opts);

      case 'steer_prompt':
        return await synthesizeSteeringPrompt(ctx, opts);

      default:
        throw new Error(`Unknown method: ${(req as any).method}`);
    }
  }
}

// ----------------------------------------------------------------------------
// CLI Runner
// ----------------------------------------------------------------------------

export async function main(): Promise<void> {
  const args = process.argv.slice(2);
  const sockIdx = args.indexOf('--socket');
  const socketPath = sockIdx !== -1 && args[sockIdx + 1] ? args[sockIdx + 1] : getDefaultSocketPath();

  if (args.includes('--help') || args.includes('-h')) {
    console.log(`PiX OS Nervous System — TypeScript Steering Daemon
Usage:
  node --experimental-strip-types cli/src/magic/steering_daemon.ts [options]

Options:
  --socket <path>   Custom UNIX domain socket path (default: ~/.cache/pixos/steering.sock)
  --test            Run self-test against daemon socket (starts daemon in-memory if needed)
  --ping            Send a quick ping to active daemon and exit
`);
    process.exit(0);
  }

  if (args.includes('--ping')) {
    const client = net.createConnection(socketPath);
    client.on('connect', () => {
      client.write(JSON.stringify({ id: 'cli-ping', method: 'ping' }) + '\n');
    });
    client.on('data', (data) => {
      console.log(data.toString('utf-8').trim());
      client.destroy();
      process.exit(0);
    });
    client.on('error', (err) => {
      console.error(`Failed to connect to steering daemon at ${socketPath}: ${err.message}`);
      process.exit(1);
    });
    return;
  }

  if (args.includes('--test')) {
    console.log(`Testing SteeringDaemon on socket: ${socketPath}...`);
    const daemon = new SteeringDaemon(socketPath);
    await daemon.start();
    console.log('Daemon started successfully. Connecting test client...');

    const client = net.createConnection(socketPath);
    let pingPassed = false;
    let readbackPassed = false;

    client.on('connect', () => {
      client.write(JSON.stringify({ id: 'test-1', method: 'ping' }) + '\n');
    });

    client.on('data', async (chunk) => {
      const resp = JSON.parse(chunk.toString('utf-8').trim()) as DaemonResponse;
      if (resp.id === 'test-1') {
        pingPassed = resp.result?.status === 'ok';
        console.log(`Ping response (latency: ${resp.latency_ms}ms):`, resp.result);

        // Send Layer 1 readback request
        const readbackReq: DaemonRequest = {
          id: 'test-2',
          method: 'steer_readback',
          params: {
            pane_text: 'Choose option:\n[1] (Recommended) Proceed\n[2] Cancel',
            session: 'test-daemon-sess',
          },
        };
        client.write(JSON.stringify(readbackReq) + '\n');
      } else if (resp.id === 'test-2') {
        readbackPassed = resp.result?.action === 'select_option';
        console.log(`Readback response (latency: ${resp.latency_ms}ms):`, resp.result);

        client.destroy();
        await daemon.stop();
        if (pingPassed && readbackPassed) {
          console.log('✓ SteeringDaemon test passed cleanly.');
          process.exit(0);
        } else {
          console.error('✗ SteeringDaemon test failed assertions.');
          process.exit(1);
        }
      }
    });

    client.on('error', async (err) => {
      console.error('Test client error:', err);
      await daemon.stop();
      process.exit(1);
    });
    return;
  }

  // Normal daemon mode
  const daemon = new SteeringDaemon(socketPath);
  try {
    await daemon.start();
    console.log(`PiX OS Steering Daemon active on socket: ${socketPath} (pid: ${process.pid})`);
  } catch (err: any) {
    console.error(`Failed to start Steering Daemon: ${err.message}`);
    process.exit(1);
  }
}

const isDirectRun =
  typeof process !== 'undefined' &&
  process.argv[1] &&
  (process.argv[1].endsWith('steering_daemon.ts') || process.argv[1].endsWith('steering_daemon.js'));

if (isDirectRun) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
