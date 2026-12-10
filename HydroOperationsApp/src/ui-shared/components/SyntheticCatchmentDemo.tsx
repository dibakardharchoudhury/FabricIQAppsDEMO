import { lazy, Suspense, useCallback, useEffect, useId, useMemo, useState } from 'react'
import {
  CATCHMENT_COVERS, CATCHMENT_THEMES, createSyntheticCatchment, simulateCatchment,
  type CatchmentSimulation, type CatchmentTheme,
} from '../syntheticCatchment'
import type { ImportedTerrain } from '../terrainModel'
import type { SyntheticCatchment } from '../syntheticCatchment'

const TerrainCanvas = lazy(() => import('./TerrainCanvas').then(module => ({ default: module.TerrainCanvas })))
export type ReferenceCatchment = { terrain: ImportedTerrain; catchment: SyntheticCatchment }
const number = (value: number, digits = 1) => value.toLocaleString(undefined, { maximumFractionDigits: digits })
const legends: Record<CatchmentTheme, string> = {
  cover: 'Invented land-cover classes. Fractions use horizontal contributing area, not sloping surface area.',
  elevation: 'Low terrain: dark green. High terrain: light ochre. Heights use an invented local datum.',
  slope: 'Yellow: 0°. Red: 60° or steeper. Slopes are calculated from mesh triangles.',
  runoff: 'Pale: 0 mm. Dark blue: 48 mm/hour. Local runoff generated during the selected hour, before routing.',
  soil: 'Pale: empty soil store. Dark blue: 100% of the assumed land-cover storage capacity.',
}

function CatchmentHydrograph({ simulation, hour }: { simulation: CatchmentSimulation; hour: number }) {
  const maximumFlow = Math.max(1, Math.ceil(simulation.peakFlowM3s * 1.1))
  const x = (time: number) => 40 + time / 72 * 640
  const y = (flow: number) => 135 - flow / maximumFlow * 110
  const points = simulation.frames.map(frame => `${x(frame.hour)},${y(frame.outletFlowM3s)}`).join(' ')
  return <div className="catchment-hydrograph">
    <h3>Synthetic rainfall and routed outlet hydrograph</h3>
    <p className="terrain-help">Blue bars: rainfall, left scale 0–48 mm/hour. Gold line: hourly mean outlet flow, right scale 0–{number(maximumFlow)} m³/s. Pink: selected hour.</p>
    <svg viewBox="0 0 720 165" role="img" aria-label="Synthetic rainfall and outlet flow over 72 hours">
      <title>Synthetic rainfall and routed outlet flow; not observations or a forecast</title>
      <desc>Maximum hourly mean outlet flow {number(simulation.peakFlowM3s, 2)} cubic metres per second at hour {simulation.peakHour}. Exact selected-hour values appear above the chart.</desc>
      <line x1="40" y1="135" x2="680" y2="135" className="catchment-axis" />
      {simulation.frames.map(frame => frame.rainfallMm > 0 && <rect key={frame.hour}
        x={x(frame.hour) - 7} y={135 - frame.rainfallMm / 48 * 110}
        width="6" height={frame.rainfallMm / 48 * 110} fill="#65bde8" opacity="0.6" />)}
      <polyline points={points} fill="none" stroke="#dca32e" strokeWidth="2.5" />
      <line x1={x(hour)} y1="20" x2={x(hour)} y2="135" stroke="#e56bb5" strokeWidth="2" />
      <circle cx={x(hour)} cy={y(simulation.frames[hour].outletFlowM3s)} r="4" fill="#dca32e" />
      {[0, 12, 24, 48, 72].map(tick => <text key={tick} x={x(tick)} y="155" textAnchor="middle">{tick} h</text>)}
      <text x="34" y="28" textAnchor="end">48</text><text x="686" y="28">{maximumFlow}</text>
      <text x="34" y="138" textAnchor="end">0</text><text x="686" y="138">0</text>
    </svg>
  </div>
}

export function SyntheticCatchmentDemo({ reference }: { reference?: ReferenceCatchment } = {}) {
  const headingId = useId()
  const catchment = useMemo(() => reference?.catchment ?? createSyntheticCatchment(), [reference])
  const [rainfallScale, setRainfallScale] = useState(1)
  const [wetness, setWetness] = useState(0.45)
  const [hour, setHour] = useState(10)
  const [playing, setPlaying] = useState(false)
  const [theme, setTheme] = useState<CatchmentTheme>('cover')
  const [showRain, setShowRain] = useState(true)
  const [selectedCell, setSelectedCell] = useState(catchment.outlet)
  const [error, setError] = useState<string>()
  const [viewerRevision, setViewerRevision] = useState(0)
  const simulation = useMemo(() => simulateCatchment(catchment, rainfallScale, wetness), [catchment, rainfallScale, wetness])
  const frame = simulation.frames[hour]
  const cell = catchment.cells[selectedCell]
  const view = useMemo(() => ({ frame, theme, showRain, selectedCell }), [frame, theme, showRain, selectedCell])
  const renderError = useCallback((message: string) => { setError(message); setPlaying(false) }, [])
  useEffect(() => {
    if (!playing || hour === 72) return
    const timer = window.setTimeout(() => {
      setHour(hour + 1)
      if (hour === 71) setPlaying(false)
    }, 650)
    return () => window.clearTimeout(timer)
  }, [playing, hour])
  const reset = () => {
    setPlaying(false); setRainfallScale(1); setWetness(0.45); setHour(10)
    setTheme('cover'); setShowRain(true); setSelectedCell(catchment.outlet)
    setError(undefined); setViewerRevision(previous => previous + 1)
  }
  const examples = [
    { index: catchment.outlet, label: 'Outlet' },
    ...Object.entries(CATCHMENT_COVERS).filter(([cover]) => catchment.cells.some(cell => cell.cover === cover)).map(([cover, definition]) => ({
      index: catchment.cells.findIndex(entry => entry.cover === cover && entry.receiver >= 0),
      label: `${definition.label} example`,
    })),
  ]
  return <section className="catchment-demo terrain-metadata" aria-labelledby={headingId}>
    <header>
      <span className="v2-eyebrow">{reference ? 'Historical reference terrain · assumed drainage · synthetic water simulation' : 'Entirely synthetic · no real location or live sources'}</span>
      <h2 id={headingId}>{reference ? 'Lauvastølvatnet demonstration' : 'Simulated Fjell catchment'}</h2>
      <p className="terrain-notice">{reference
        ? 'Real historical terrain over a 139.44 km² rectangular extract, NOT a delineated Lauvastølvatnet catchment. The entire rectangle is an explicitly assumed demonstration contributing area. Routing, rainfall, soil properties and discharge are synthetic, not calibrated or operational. The gold destination is an assumed point inside lake 1885, not a surveyed outlet. No Fabric asset relationships or live sources are used.'
        : 'Invented terrain, land cover, rainfall and hydrological parameters. Generated in this browser, not a Rasputin run, DEM-derived catchment, calibrated model or operational forecast. Nothing is linked to Fabric assets or saved.'}</p>
    </header>
    <dl className="catchment-summary">
      <div><dt>{reference ? 'Assumed rectangle contributing area' : 'Horizontal catchment area'}</dt><dd>{number(catchment.areaM2 / 1e6, 2)} km²</dd></div>
      <div><dt>{reference ? 'Historical terrain elevation (NN54)' : 'Local elevation range'}</dt><dd>{number(catchment.bounds.min[2], 0)}–{number(catchment.bounds.max[2], 0)} m</dd></div>
      <div><dt>Maximum hourly outlet flow</dt><dd>{number(simulation.peakFlowM3s, 2)} m³/s · hour {simulation.peakHour}</dd></div>
      <div><dt>{reference ? 'Assumed routing' : 'Drainage'}</dt><dd>One {reference ? 'assumed destination' : 'constructed outlet'} · {catchment.cells.length.toLocaleString()} {reference ? 'aggregated control' : 'terrain'} cells</dd></div>
    </dl>
    <div className="catchment-scenario">
      <label>Rainfall multiplier: {number(rainfallScale, 2)}×
        <input aria-label="Synthetic rainfall multiplier" type="range" min="0" max="3" step="0.25" value={rainfallScale}
          onChange={event => { setPlaying(false); setHour(0); setRainfallScale(Number(event.target.value)) }} />
      </label>
      <label>Initial soil saturation: {number(wetness * 100, 0)}%
        <input aria-label="Initial synthetic soil saturation" type="range" min="0" max="1" step="0.05" value={wetness}
          onChange={event => { setPlaying(false); setHour(0); setWetness(Number(event.target.value)) }} />
      </label>
      <button type="button" onClick={reset}>Reset catchment simulation</button>
    </div>
    <p className="terrain-help">A spatially uniform, invented 24-hour storm (86 mm at 1×), followed by 48 dry hours. {reference
      ? 'Assumed shortest-path routing connects 400 m aggregated control areas to the lake destination. It can cross real divides and rise uphill; it does not identify natural drainage, NVE rivers, regulated transfers or tunnels.'
      : 'Steepest descending mesh edges route water to the outlet; there are no inferred real-world rivers.'}</p>
    <div className="catchment-theme-controls" role="group" aria-label="Synthetic terrain colour theme">
      {CATCHMENT_THEMES.map(entry => <button key={entry.id} type="button" aria-pressed={theme === entry.id}
        onClick={() => setTheme(entry.id)}>{entry.label}</button>)}
      <label><input type="checkbox" checked={showRain} onChange={event => setShowRain(event.target.checked)} />Show rainfall columns</label>
    </div>
    <p className="terrain-help" aria-live="polite">{reference && theme === 'cover'
      ? 'Simplified dominant AR50 groups per 400 m control area, not exact triangle fractions. Water includes all mapped water in the rectangle; agriculture maps to grassland and developed areas to the low-storage rock group for this demonstration.'
      : reference && theme === 'elevation' ? 'Dark green to light ochre: low to high aggregated control-area elevation in historical NN54, not NN2000.'
        : reference && theme === 'slope' ? 'Yellow: 0°. Red: 60° or steeper. Area-weighted mean of source triangle slopes per control area.'
        : legends[theme]}</p>
    <div className="catchment-cover-legend" aria-label="Synthetic land cover composition">
      {Object.entries(CATCHMENT_COVERS).map(([key, definition]) => <span key={key}>
        <i style={{ background: definition.colour }} />{definition.label}: {number(catchment.coverAreaM2[key as keyof typeof CATCHMENT_COVERS] / catchment.areaM2 * 100)}%
      </span>)}
    </div>
    {error ? <div role="alert" className="terrain-error">{error}<button type="button" onClick={() => {
      setError(undefined); setViewerRevision(previous => previous + 1)
    }}>Retry synthetic viewer</button></div>
      : <Suspense fallback={<p role="status">Building synthetic 3D catchment...</p>}>
        <TerrainCanvas key={viewerRevision} terrain={reference?.terrain ?? catchment}
          name={reference ? 'Lauvastølvatnet historical terrain with assumed drainage simulation' : 'Synthetic Fjell catchment (invented)'}
          catchment={catchment} view={view} onPick={setSelectedCell} onError={renderError} />
      </Suspense>}
    <div className="catchment-time-controls">
      <button type="button" aria-pressed={playing} onClick={() => { if (hour === 72) setHour(0); setPlaying(previous => !previous) }}>
        {playing ? 'Pause simulation' : 'Play simulation'}
      </button>
      <label>Selected hour: {hour} / 72
        <input type="range" min="0" max="72" step="1" aria-label="Simulation hour" value={hour}
          onChange={event => { setPlaying(false); setHour(Number(event.target.value)) }} />
      </label>
    </div>
    <dl className="catchment-summary" aria-label="Selected synthetic hour">
      <div><dt>Rainfall this hour</dt><dd>{number(frame.rainfallMm, 2)} mm</dd></div>
      <div><dt>Hourly mean outlet flow</dt><dd>{number(frame.outletFlowM3s, 2)} m³/s</dd></div>
      <div><dt>Cumulative outlet volume</dt><dd>{number(frame.outletTotalM3, 0)} m³</dd></div>
      <div><dt>Water still in routing stores</dt><dd>{number(frame.routingStorageM3, 0)} m³</dd></div>
    </dl>
    <CatchmentHydrograph simulation={simulation} hour={hour} />
    <section className="catchment-inspector" aria-label="Synthetic cell inspection">
      <label>Inspect synthetic terrain
        <select value={selectedCell} onChange={event => setSelectedCell(Number(event.target.value))}>
          {examples.map(example => <option key={example.label} value={example.index}>{example.label}</option>)}
          {!examples.some(example => example.index === selectedCell)
            && <option value={selectedCell}>Picked cell {selectedCell + 1}</option>}
        </select>
      </label>
      <p>Click the 3D surface or choose an example above. Pink marks the selected cell; the gold sphere marks {reference ? 'the assumed destination, not a surveyed outlet' : 'the outlet'}.</p>
      <dl className="catchment-summary">
        <div><dt>Cell {selectedCell + 1} · {CATCHMENT_COVERS[cell.cover].label}</dt><dd>{number(cell.elevation)} m · slope {number(cell.slopeDegrees)}°</dd></div>
        <div><dt>Upstream contributing area</dt><dd>{number(cell.contributingM2 / 1e6, 3)} km²</dd></div>
        <div><dt>Generated local runoff / soil saturation</dt><dd>{number(frame.runoffMm[selectedCell], 2)} mm / {number(frame.soilFraction[selectedCell] * 100)}%</dd></div>
        <div><dt>Hourly mean routed flow</dt><dd>{number(frame.flowM3s[selectedCell], 2)} m³/s</dd></div>
      </dl>
    </section>
    <details className="catchment-assumptions">
      <summary>Simulation assumptions and water balance</summary>
      <p>Rainfall splits into immediate runoff and an assumed soil store. Excess soil water also becomes runoff.
        Forest/grass/wetland/rock/water storage capacities are 85/55/25/6/1 mm, with bypass fractions 8/15/25/70/100%.
        Each hour 1.5% of the retained soil water leaves as deep drainage. A simple linear-reservoir cascade
        routes generated runoff {reference ? 'along assumed pathways, regardless of terrain gradient,' : 'downhill'} with assumed travel times (not calibrated river hydraulics).
        Water cells are not lake-level or reservoir-operation models.</p>
      <p>No snow, glacier melt, evaporation, groundwater return, reservoirs, diversions or water-level simulation.
        Channel widths and rainfall columns are visual encodings, not measured physical dimensions.
        {reference ? 'Control areas aggregate horizontal source-triangle shares onto a 400 m grid. Cell heights and slopes are area-weighted; the marker lies at a representative mesh vertex, not the control-area mean elevation.'
          : 'Cells are vertex-centred control areas allocated from adjacent triangles. There are no real dates or geographic coordinates.'}</p>
      <dl className="catchment-summary">
        <div><dt>Cumulative rainfall input</dt><dd>{number(frame.rainfallTotalM3, 0)} m³</dd></div>
        <div><dt>Change in soil storage since hour 0</dt><dd>{number(frame.soilStorageM3 - simulation.initialStorageM3, 0)} m³</dd></div>
        <div><dt>Cumulative deep drainage</dt><dd>{number(frame.drainageTotalM3, 0)} m³</dd></div>
        <div><dt>Balance residual</dt><dd>{number(frame.balanceErrorM3, 6)} m³</dd></div>
      </dl>
      <p>Rainfall = outlet volume + change in soil storage + routing storage + deep drainage (before display rounding).
        A dry scenario can lose initial soil water to deep drainage without generating river flow.</p>
    </details>
    {reference && <details className="catchment-assumptions">
      <summary>Lauvastølvatnet source provenance and limitations</summary>
      <p>{reference.terrain.manifest.source}</p>
      <p>{reference.terrain.manifest.attribution}</p>
      <p>{reference.terrain.manifest.verticalDatum}. Mesh SHA-256: <code>{reference.terrain.manifest.meshSha256}</code>.</p>
      <p>5 m mesh tolerance describes fit to historical DTM10, not surveyed or shoreline accuracy.
        The PLY retains EPSG:3045 in its header; coordinates were verified equivalent to EPSG:25833 in always-XY metre representation.
        AR50 grouping uses dominant face codes and whole control areas, not exact class-fraction areas.
        No bathymetry, observed lake levels, real rainfall, discharge or engineered transfers are supplied.
        This static reference dataset is separate from runtime Fabric sources; loaded analytical arrays remain only in page memory.</p>
    </details>}
  </section>
}
