import { useEffect, useState } from 'react'
import type { BacktestResult, StrategyConfig } from '../../types'
import Spinner from '../Spinner'
import AnnualReturnsChart from './AnnualReturnsChart'
import DrawdownChart from './DrawdownChart'
import EquityChart from './EquityChart'
import MetricsGrid from './MetricsGrid'
import SurvivalPanel from './SurvivalPanel'
import RollingChart from './RollingChart'
import TradesPanel from './TradesPanel'
import MonteCarloPanel from './MonteCarloPanel'
import PerturbationsPanel from './PerturbationsPanel'
import RobustnessPanel from './RobustnessPanel'
import AttributionPanel from './AttributionPanel'

interface Props {
  result: BacktestResult | null
  loading: boolean
  elapsedSec?: number
  config: StrategyConfig
}

type ChartTab = 'equity' | 'drawdown' | 'rolling-sharpe' | 'rolling-returns' | 'annual' | 'monte-carlo' | 'robustness' | 'attribution' | 'perturbations' | 'trades'

const TABS: { key: ChartTab; label: string }[] = [
  { key: 'equity', label: 'Equity Curve' },
  { key: 'drawdown', label: 'Drawdown' },
  { key: 'rolling-sharpe', label: 'Rolling Sharpe' },
  { key: 'rolling-returns', label: 'Rolling Returns' },
  { key: 'annual', label: 'Annual Returns' },
  { key: 'monte-carlo', label: 'Monte Carlo' },
  { key: 'robustness', label: 'Robustness' },
  { key: 'attribution', label: 'Attribution' },
  { key: 'perturbations', label: 'Perturbations' },
  { key: 'trades', label: 'Trades' },
]

export default function Results({ result, loading, elapsedSec, config }: Props) {
  const [activeTab, setActiveTab] = useState<ChartTab>('equity')
  // Keep visited data-fetching tabs mounted across tab switches (avoids
  // unmounting active perturbation pollers and prevents re-fetching trades/MC/attribution).
  const [mountedTabs, setMountedTabs] = useState<Set<ChartTab>>(() => new Set(['equity']))

  const selectTab = (tab: ChartTab) => {
    setActiveTab(tab)
    setMountedTabs((prev) => (prev.has(tab) ? prev : new Set(prev).add(tab)))
  }

  // When a brand-new backtest result arrives, reset result-scoped lazy tabs
  // (preserve 'perturbations' if already mounted so any active job poller keeps running).
  useEffect(() => {
    setMountedTabs((prev) => {
      const next = new Set<ChartTab>([activeTab])
      if (prev.has('perturbations')) next.add('perturbations')
      return next
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [result])

  if (loading) {
    return (
      <div className="card flex min-h-[480px] items-center justify-center p-12">
        <Spinner size={56} elapsedSec={elapsedSec} />
      </div>
    )
  }

  // No result yet: render empty-state hint for result-dependent tabs, while
  // keeping PerturbationsPanel mounted (hidden) once visited so active pollers survive tab switches.
  if (!result && activeTab !== 'perturbations') {
    return (
      <div className="card flex min-h-[480px] flex-col">
        <div className="flex overflow-x-auto border-b border-[var(--border-color-light)] bg-[var(--paper-bg)]">
          {TABS.map(({ key, label }) => (
            <button
              key={key}
              onClick={() => selectTab(key)}
              className={activeTab === key ? 'tab-btn-active' : 'tab-btn'}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="flex flex-1 flex-col items-center justify-center gap-4 p-12 text-center">
          <div className="flex h-16 w-16 items-center justify-center rounded-none bg-[var(--paper-bg)] text-[var(--text-muted)] border border-[var(--border-color)]">
            <svg className="h-8 w-8 text-[var(--text-muted)]" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5}
                d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z" />
            </svg>
          </div>
          <div>
            <p className="text-base font-semibold text-[var(--text-main)]">
              No results yet
            </p>
            <p className="mt-1 text-sm text-[var(--text-muted)]">
              Configure your strategy and click Run Backtest — or open the Perturbations tab to review saved sensitivity jobs
            </p>
          </div>
        </div>
        {mountedTabs.has('perturbations') && (
          <div className="hidden"><PerturbationsPanel config={config} /></div>
        )}
      </div>
    )
  }

  const equityCurve = result?.equityCurve ?? []
  const annualReturns = result?.annualReturns ?? []
  const metrics = result?.metrics ?? null

  return (
    <div className="grid gap-6 grid-cols-1">
      {/* Charts card — full width; metrics live under the equity curve */}
      <div className="card overflow-hidden flex flex-col justify-between">
        <div>
          {/* Tab bar */}
          <div className="flex overflow-x-auto border-b border-[var(--border-color-light)] bg-[var(--paper-bg)]">
            {TABS.map(({ key, label }) => (
              <button
                key={key}
                onClick={() => selectTab(key)}
                className={activeTab === key ? 'tab-btn-active' : 'tab-btn'}
              >
                {label}
              </button>
            ))}
          </div>

          {/* Chart area */}
          <div className="p-4">
            {activeTab === 'equity' && (
              <div>
                <p className="mb-3 text-xs text-[var(--text-muted)]">Log-scale equity curve — $100,000 initial investment</p>
                <EquityChart data={equityCurve} />

                {/* Metrics under the chart */}
                <div className="mt-6 flex flex-col gap-3">
                  <div className="flex items-center justify-between border-b pb-2 border-[var(--border-color-light)]">
                    <h3 className="text-xs font-bold uppercase tracking-wider text-[var(--text-muted)] px-1">
                      Performance Metrics
                    </h3>
                  </div>
                  {metrics ? (
                    <>
                      <MetricsGrid metrics={metrics} />
                      {result?.survival && (
                        <SurvivalPanel survival={result.survival} strategyId={config.strategyId} />
                      )}
                    </>
                  ) : (
                    <p className="px-1 text-xs text-[var(--text-muted)]">
                      Run a backtest to populate metrics.
                    </p>
                  )}
                </div>
              </div>
            )}
            {activeTab === 'drawdown' && (
              <div>
                <p className="mb-3 text-xs text-[var(--text-muted)]">Underwater curve — drawdown from rolling peak (%)</p>
                <DrawdownChart data={equityCurve} />
              </div>
            )}
            {activeTab === 'rolling-sharpe' && (
              <div>
                <p className="mb-3 text-xs text-[var(--text-muted)]">Rolling 52-week Sharpe ratio — dashed line at 1.0</p>
                <RollingChart data={equityCurve} mode="sharpe" />
              </div>
            )}
            {activeTab === 'rolling-returns' && (
              <div>
                <p className="mb-3 text-xs text-[var(--text-muted)]">Rolling 52-week return vs. benchmark (%)</p>
                <RollingChart data={equityCurve} mode="returns" />
              </div>
            )}
            {activeTab === 'annual' && (
              <div>
                <p className="mb-3 text-xs text-[var(--text-muted)]">Calendar-year returns — portfolio vs. benchmark</p>
                <AnnualReturnsChart data={annualReturns} />
              </div>
            )}
            {mountedTabs.has('monte-carlo') && (
              <div className={activeTab === 'monte-carlo' ? '' : 'hidden'}>
                <p className="mb-3 text-xs text-[var(--text-muted)]">
                  What could the future look like if returns resemble this backtest? Block-bootstrapped paths from the daily returns.
                </p>
                <MonteCarloPanel curve={equityCurve} simId={result?.runSimId} />
              </div>
            )}
            {mountedTabs.has('robustness') && (
              <div className={activeTab === 'robustness' ? '' : 'hidden'}>
                <p className="mb-3 text-xs text-[var(--text-muted)]">
                  Start-date sensitivity — every possible investment window inside the backtest
                </p>
                <RobustnessPanel curve={equityCurve} />
              </div>
            )}
            {mountedTabs.has('attribution') && (
              <div className={activeTab === 'attribution' ? '' : 'hidden'}>
                <p className="mb-3 text-xs text-[var(--text-muted)]">
                  Alpha or repackaged beta? Daily excess returns regressed on Fama-French factors (CAPM → FF5+Mom).
                </p>
                <AttributionPanel curve={equityCurve} />
              </div>
            )}
            {mountedTabs.has('perturbations') && (
              <div className={activeTab === 'perturbations' ? '' : 'hidden'}>
                <p className="mb-3 text-xs text-[var(--text-muted)]">
                  Parameter sensitivity — is the current config a robust plateau or a fitted peak?
                </p>
                <PerturbationsPanel config={config} />
              </div>
            )}
            {mountedTabs.has('trades') && (
              <div className={activeTab === 'trades' ? '' : 'hidden'}>
                <p className="mb-3 text-xs text-[var(--text-muted)]">
                  Transactions recorded by the simulation run
                </p>
                {result?.runSimId && equityCurve.length > 1 ? (
                  <TradesPanel
                    simId={result.runSimId}
                    start={equityCurve[0].date}
                    end={equityCurve[equityCurve.length - 1].date}
                  />
                ) : (
                  <p className="py-6 text-center text-sm text-[var(--text-muted)]">
                    Trades are available after running a backtest.
                  </p>
                )}
              </div>
            )}
          </div>
        </div>
      </div>

    </div>
  )
}
