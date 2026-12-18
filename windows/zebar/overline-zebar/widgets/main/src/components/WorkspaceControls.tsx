import { chipStyles } from '@overline-zebar/ui';
import { AnimatePresence, motion } from 'framer-motion';
import { tailwindConfig } from '../main';
import { cn } from '../utils/cn';
import type { LwmMonitor } from '../utils/useLwmWorkspaces';

type WorkspaceControlsProps = {
  monitor: LwmMonitor | null;
  onFocusWorkspace: (index: number) => void;
};

export function WorkspaceControls({
  monitor,
  onFocusWorkspace,
}: WorkspaceControlsProps) {
  if (!monitor) return null;

  // LeopardWM always allocates 9 workspaces per monitor; only show the ones
  // that are in use, plus whichever one is currently focused.
  const workspaces = monitor.workspaces.filter((w) => !w.is_empty || w.is_focused);
  const focusedWorkspace = workspaces.find((w) => w.is_focused);

  const borderRadius = tailwindConfig.theme.borderRadius['2xl'];
  const springConfig = { type: 'spring', stiffness: 300, damping: 30 };

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    if (!focusedWorkspace) return;

    const delta = e.deltaY > 0 ? 1 : -1;
    const index = workspaces.indexOf(focusedWorkspace);
    const next = workspaces[index + delta];

    if (next) {
      onFocusWorkspace(next.index);
    }
  };

  return (
    <AnimatePresence>
      <motion.div
        onWheel={handleWheel}
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={springConfig}
        layout="size"
        className={cn(
          chipStyles,
          'flex items-center gap-1 p-1 h-full rounded-2xl select-none overflow-hidden transition-[width] duration-200 ease-out'
        )}
      >
        {workspaces.map((workspace) => {
          const isActive = workspace.is_focused;
          const label = workspace.name ?? String(workspace.index + 1);

          return (
            <motion.button
              key={workspace.index}
              transition={springConfig}
              onClick={() => onFocusWorkspace(workspace.index)}
              className="relative touch-hitbox flex items-center justify-center px-1 min-w-0 max-w-[10rem] h-full"
              style={{ WebkitTapHighlightColor: 'transparent' }}
            >
              {isActive && (
                <motion.span
                  layoutId="activeWorkspace"
                  transition={springConfig}
                  className="absolute w-full h-full inset-0 bg-primary border border-primary-border drop-shadow-sm z-0"
                  style={{ borderRadius: `calc(${borderRadius} - 0.25rem)` }}
                />
              )}
              <motion.span
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
                exit={{ opacity: 0 }}
                transition={{ duration: 0.2 }}
                className={cn(
                  'relative z-10 px-0.5 w-full h-full leading-none text-center flex items-center justify-center',
                  'transition-colors ease-in-out duration-200',
                  isActive
                    ? 'text-primary-text font-medium'
                    : 'text-text-muted hover:text-text transition-colors'
                )}
              >
                <span className="truncate block min-w-0">{label}</span>
              </motion.span>
            </motion.button>
          );
        })}
      </motion.div>
    </AnimatePresence>
  );
}
