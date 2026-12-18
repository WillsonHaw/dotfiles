import { currentMonitor } from '@tauri-apps/api/window';
import { useEffect, useRef, useState } from 'react';
import * as zebar from 'zebar';

export type LwmWorkspace = {
  index: number;
  name: string | null;
  is_focused: boolean;
  is_empty: boolean;
};

export type LwmMonitor = {
  device: string;
  is_focused: boolean;
  workspaces: LwmWorkspace[];
};

type LwmSnapshot = {
  monitors: LwmMonitor[];
};

// Absolute path, since shellSpawn launches a real OS process rather than
// fetching a served asset. `.glzr/zebar` is a stable, documented location.
const SCRIPT_PATH = 'C:\\Users\\sLumpy\\.glzr\\zebar\\get_lwm_workspaces.ps1';

// The script exits after 90s without a heartbeat; see its header for why.
const HEARTBEAT_INTERVAL_MS = 5_000;
const RESPAWN_DELAY_MS = 2_000;

export function useLwmWorkspaces() {
  const [monitors, setMonitors] = useState<LwmMonitor[]>([]);
  const [deviceName, setDeviceName] = useState<string | null>(null);
  const processRef = useRef<Awaited<
    ReturnType<typeof zebar.shellSpawn>
  > | null>(null);

  useEffect(() => {
    let cancelled = false;
    let respawnTimer: number | undefined;

    currentMonitor().then((monitor) => {
      if (!cancelled) {
        setDeviceName(monitor?.name ?? null);
      }
    });

    const scheduleRespawn = () => {
      if (!cancelled) {
        respawnTimer = window.setTimeout(spawn, RESPAWN_DELAY_MS);
      }
    };

    const spawn = () => {
      zebar
        .shellSpawn('powershell.exe', [
          '-NoProfile',
          '-ExecutionPolicy',
          'Bypass',
          '-File',
          SCRIPT_PATH,
        ])
        .then((process) => {
          if (cancelled) {
            process.kill();

            return;
          }

          processRef.current = process;
          process.write('\n');

          process.onStdout((line) => {
            try {
              const snapshot = JSON.parse(line) as LwmSnapshot;

              if (Array.isArray(snapshot.monitors)) {
                setMonitors(snapshot.monitors);
              }
            } catch {
              // Ignore partial/malformed lines from the pipe.
            }
          });

          process.onStderr((line) => console.error('[lwm]', line));

          // The subscriber exits on its own if heartbeats lapse (e.g. timers
          // throttled while this page was hidden), so bring it back.
          process.onExit(() => {
            if (processRef.current === process) {
              processRef.current = null;
            }

            scheduleRespawn();
          });
        })
        .catch((err) => {
          console.error('[lwm] Failed to start subscriber:', err);
          scheduleRespawn();
        });
    };

    spawn();

    const heartbeat = window.setInterval(
      () => processRef.current?.write('\n'),
      HEARTBEAT_INTERVAL_MS
    );

    return () => {
      cancelled = true;
      window.clearInterval(heartbeat);
      window.clearTimeout(respawnTimer);
      processRef.current?.kill();
    };
  }, []);

  const monitor =
    monitors.find((m) => m.device === deviceName) ??
    monitors.find((m) => m.is_focused) ??
    monitors[0] ??
    null;

  const focusWorkspace = (index: number) => {
    // The CLI/IPC switch commands are 1-based; snapshot indices are 0-based.
    const args = ['workspace', String(index + 1)];

    if (monitor?.device) {
      args.push('--monitor', monitor.device);
    }

    zebar
      .shellExec('lwm', args)
      .catch((err) => console.error('[lwm] Failed to focus workspace:', err));
  };

  return { monitor, focusWorkspace };
}
