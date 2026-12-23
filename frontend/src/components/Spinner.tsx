function formatElapsed(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  const m = Math.floor(s / 60)
  const rem = s % 60
  return m > 0 ? `${m}m ${String(rem).padStart(2, '0')}s` : `${rem}s`
}

export default function Spinner({ size = 40, elapsedSec }: { size?: number; elapsedSec?: number }) {
  const showElapsed = typeof elapsedSec === 'number' && elapsedSec >= 0
  return (
    <div className="flex flex-col items-center gap-4 w-72 max-w-full text-center">
      <div className="w-full border-2 border-[var(--border-color)] h-6 p-0.5 bg-[var(--paper-bg)]">
        <div
          className="h-full bg-[var(--border-color-light)] animate-progress-hatch"
          style={{
            backgroundImage: 'linear-gradient(45deg, var(--border-color) 25%, transparent 25%, transparent 50%, var(--border-color) 50%, var(--border-color) 75%, transparent 75%, transparent)',
            backgroundSize: '32px 32px'
          }}
          role="progressbar"
          aria-label="Loading"
        />
      </div>
      <p className="text-[10px] font-bold uppercase tracking-wider text-[var(--text-muted)] animate-pulse">
        Running backtest…{showElapsed ? ` (${formatElapsed(elapsedSec)})` : ''}
      </p>
      {showElapsed && elapsedSec >= 20 && (
        <p className="text-xs text-[var(--text-muted)]">
          Long date ranges can take several minutes on Portfolio123 — progress stays alive even if you switch tabs.
        </p>
      )}
    </div>
  )
}
