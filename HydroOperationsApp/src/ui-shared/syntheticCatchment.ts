import type { TerrainMesh } from './terrainModel'

export const CATCHMENT_COVERS = {
  forest: { label: 'Forest', colour: '#347650', capacityMm: 85, bypass: 0.08 },
  grass: { label: 'Grassland', colour: '#a5b86b', capacityMm: 55, bypass: 0.15 },
  wetland: { label: 'Wetland', colour: '#467f91', capacityMm: 25, bypass: 0.25 },
  rock: { label: 'Bare rock', colour: '#a69a92', capacityMm: 6, bypass: 0.7 },
  water: { label: 'Water', colour: '#57b7de', capacityMm: 1, bypass: 1 },
} as const
export type CatchmentCover = keyof typeof CATCHMENT_COVERS
export type CatchmentTheme = 'cover' | 'elevation' | 'slope' | 'runoff' | 'soil'
export const CATCHMENT_THEMES: { id: CatchmentTheme; label: string }[] = [
  { id: 'cover', label: 'Land cover' }, { id: 'elevation', label: 'Elevation' },
  { id: 'slope', label: 'Slope' }, { id: 'runoff', label: 'Hourly runoff' },
  { id: 'soil', label: 'Soil saturation' },
]
export type CatchmentCell = {
  areaM2: number; elevation: number; slopeDegrees: number; cover: CatchmentCover
  receiver: number; contributingM2: number; travelHours: number
}
export type SyntheticCatchment = TerrainMesh & {
  cells: CatchmentCell[]
  descending: number[]
  boundary: number[]
  streams: number[]
  outlet: number
  areaM2: number
  coverAreaM2: Record<CatchmentCover, number>
  vertexCells?: Int32Array
  boundaryPositions?: Float32Array
  riverNetwork?: {
    sourceSha256: string; sourceReaches: number; connectedReaches: number; terrainDirectionChecks: number
    referenceAreaM2: number; excludedAreaM2: number; captureMetres: number
    rejected: { outsideTerrain: number; uphillOver10m: number }
    reaches: { cell: number; objectId: number; reachId: string; kind: string; positions: Float32Array; dropM: number }[]
  }
}
export type CatchmentFrame = {
  hour: number; rainfallMm: number; rainfallTotalM3: number
  outletFlowM3s: number; outletTotalM3: number
  soilStorageM3: number; routingStorageM3: number; drainageTotalM3: number
  balanceErrorM3: number
  runoffMm: Float32Array; soilFraction: Float32Array; flowM3s: Float32Array
}
export type CatchmentSimulation = {
  frames: CatchmentFrame[]
  initialStorageM3: number
  peakFlowM3s: number
  peakHour: number
}

/** An invented local-metre valley, not a DEM, Rasputin export or real asset topology. */
export function createSyntheticCatchment(): SyntheticCatchment {
  const columns = 41
  const rows = 49
  const count = columns * rows
  const positions = new Float32Array(count * 3)
  const indices: number[] = []
  const cells: CatchmentCell[] = []
  for (let row = 0; row < rows; row++) {
    const v = row / (rows - 1)
    const width = 600 + 1200 * Math.sin(v * Math.PI / 2)
    const bend = 180 * Math.sin(v * Math.PI * 2) * Math.sin(v * Math.PI)
    for (let column = 0; column < columns; column++) {
      const u = 2 * column / (columns - 1) - 1
      const index = row * columns + column
      const height = 576 * v + (380 + 50 * Math.sin(3 * Math.PI * v) ** 2) * u ** 2
        + 25 * Math.sin(3 * Math.PI * u) ** 2 * u ** 2
      positions.set([bend + u * width, height, -4800 * v], index * 3)
      const cover: CatchmentCover = Math.abs(u) > 0.65 && v > 0.4 ? 'rock'
        : Math.abs(u) < 0.24 && v < 0.4 ? 'wetland'
          : v < 0.7 && Math.abs(u) > 0.24 ? 'forest' : 'grass'
      cells.push({ areaM2: 0, elevation: 220 + height, slopeDegrees: 0, cover,
        receiver: -1, contributingM2: 0, travelHours: 0.5 })
      if (row < rows - 1 && column < columns - 1) {
        indices.push(index, index + 1, index + columns, index + 1, index + columns + 1, index + columns)
      }
    }
  }
  const neighbours = Array.from({ length: count }, () => new Set<number>())
  for (let at = 0; at < indices.length; at += 3) {
    const triangle = indices.slice(at, at + 3)
    const [a, b, c] = triangle
    const dx1 = positions[b * 3] - positions[a * 3]
    const dz1 = positions[b * 3 + 2] - positions[a * 3 + 2]
    const dy1 = positions[b * 3 + 1] - positions[a * 3 + 1]
    const dx2 = positions[c * 3] - positions[a * 3]
    const dz2 = positions[c * 3 + 2] - positions[a * 3 + 2]
    const dy2 = positions[c * 3 + 1] - positions[a * 3 + 1]
    const determinant = dx1 * dz2 - dx2 * dz1
    const area = Math.abs(determinant) / 2
    const gx = (dy1 * dz2 - dy2 * dz1) / determinant
    const gz = (dx1 * dy2 - dx2 * dy1) / determinant
    const slope = Math.atan(Math.hypot(gx, gz)) * 180 / Math.PI
    for (const index of triangle) {
      cells[index].areaM2 += area / 3
      cells[index].slopeDegrees += slope * area / 3
      for (const other of triangle) if (index !== other) neighbours[index].add(other)
    }
  }
  for (let index = 0; index < count; index++) {
    const cell = cells[index]
    cell.slopeDegrees /= cell.areaM2
    cell.contributingM2 = cell.areaM2
    let steepest = 0
    for (const next of neighbours[index]) {
      const distance = Math.hypot(positions[index * 3] - positions[next * 3],
        positions[index * 3 + 2] - positions[next * 3 + 2])
      const grade = (cell.elevation - cells[next].elevation) / distance
      if (grade > steepest) {
        steepest = grade
        cell.receiver = next
        cell.travelHours = Math.max(0.2, distance / 350 + 0.1)
      }
    }
  }
  const descending = cells.map((_, index) => index).sort((a, b) => cells[b].elevation - cells[a].elevation)
  for (const index of descending) {
    const cell = cells[index]
    if (cell.receiver >= 0) cells[cell.receiver].contributingM2 += cell.contributingM2
  }
  const sinks = cells.flatMap((cell, index) => cell.receiver < 0 ? [index] : [])
  if (sinks.length !== 1) throw new Error('Synthetic terrain must drain to exactly one outlet.')
  const coverAreaM2 = { forest: 0, grass: 0, wetland: 0, rock: 0, water: 0 }
  for (const cell of cells) coverAreaM2[cell.cover] += cell.areaM2
  const areaM2 = cells.reduce((sum, cell) => sum + cell.areaM2, 0)
  const boundary = [
    ...Array.from({ length: columns }, (_, column) => column),
    ...Array.from({ length: rows - 1 }, (_, row) => (row + 1) * columns + columns - 1),
    ...Array.from({ length: columns - 1 }, (_, column) => count - 2 - column),
    ...Array.from({ length: rows - 2 }, (_, row) => (rows - 2 - row) * columns),
    0,
  ]
  const xs = cells.map((_, index) => positions[index * 3])
  return {
    positions, indices: Uint32Array.from(indices), cells, descending, boundary,
    streams: descending.filter(index => cells[index].receiver >= 0 && cells[index].contributingM2 >= areaM2 * 0.012),
    outlet: sinks[0], areaM2, coverAreaM2, origin: [0, 0, 220], ignoredFaceProperties: [],
    bounds: { min: [Math.min(...xs), 0, 220], max: [Math.max(...xs), 4800, Math.max(...cells.map(cell => cell.elevation))] },
  }
}

export function simulateCatchment(
  catchment: SyntheticCatchment, rainfallScale = 1, initialWetness = 0.45,
): CatchmentSimulation {
  if (!Number.isFinite(rainfallScale) || rainfallScale < 0 || rainfallScale > 3
    || !Number.isFinite(initialWetness) || initialWetness < 0 || initialWetness > 1) {
    throw new Error('Synthetic rainfall scale must be 0–3 and initial soil saturation must be 0–1.')
  }
  const { cells, descending, areaM2 } = catchment
  const storm = [0, 0, 0, 1, 2, 4, 8, 12, 16, 12, 8, 4, 2, 1, 0, 0, 0, 0, 2, 4, 6, 3, 1, 0]
  const soil = cells.map(cell => CATCHMENT_COVERS[cell.cover].capacityMm * initialWetness)
  const routing = new Float64Array(cells.length)
  const initialStorageM3 = cells.reduce((sum, cell, index) => sum + soil[index] * cell.areaM2 / 1000, 0)
  let rainfallTotalM3 = 0
  let outletTotalM3 = 0
  let drainageTotalM3 = 0
  const frames: CatchmentFrame[] = [{
    hour: 0, rainfallMm: 0, rainfallTotalM3: 0, outletFlowM3s: 0, outletTotalM3: 0,
    soilStorageM3: initialStorageM3, routingStorageM3: 0, drainageTotalM3: 0, balanceErrorM3: 0,
    runoffMm: new Float32Array(cells.length), soilFraction: new Float32Array(cells.length).fill(initialWetness),
    flowM3s: new Float32Array(cells.length),
  }]
  for (let hour = 1; hour <= 72; hour++) {
    const rainfallMm = (storm[hour - 1] ?? 0) * rainfallScale
    rainfallTotalM3 += rainfallMm * areaM2 / 1000
    const runoffMm = new Float32Array(cells.length)
    const soilFraction = new Float32Array(cells.length)
    const flowM3s = new Float32Array(cells.length)
    let soilStorageM3 = 0
    let routingStorageM3 = 0
    let outletFlowM3s = 0
    for (const index of descending) {
      const cell = cells[index]
      const cover = CATCHMENT_COVERS[cell.cover]
      const infiltrated = soil[index] + rainfallMm * (1 - cover.bypass)
      const excess = Math.max(0, infiltrated - cover.capacityMm)
      const retained = Math.min(cover.capacityMm, infiltrated)
      const drainage = retained * 0.015
      soil[index] = retained - drainage
      soilStorageM3 += soil[index] * cell.areaM2 / 1000
      drainageTotalM3 += drainage * cell.areaM2 / 1000
      const runoff = rainfallMm * cover.bypass + excess
      runoffMm[index] = runoff
      soilFraction[index] = soil[index] / cover.capacityMm
      const available = routing[index] + runoff * cell.areaM2 / 1000
      const released = available * (1 - Math.exp(-1 / cell.travelHours))
      routing[index] = available - released
      routingStorageM3 += routing[index]
      flowM3s[index] = released / 3600
      if (cell.receiver >= 0) routing[cell.receiver] += released
      else { outletTotalM3 += released; outletFlowM3s = released / 3600 }
    }
    frames.push({ hour, rainfallMm, rainfallTotalM3, outletFlowM3s, outletTotalM3,
      soilStorageM3, routingStorageM3, drainageTotalM3,
      balanceErrorM3: rainfallTotalM3 + initialStorageM3 - soilStorageM3 - routingStorageM3 - drainageTotalM3 - outletTotalM3,
      runoffMm, soilFraction, flowM3s })
  }
  const peak = frames.reduce((best, frame) => frame.outletFlowM3s > best.outletFlowM3s ? frame : best, frames[0])
  return { frames, initialStorageM3, peakFlowM3s: peak.outletFlowM3s, peakHour: peak.hour }
}

export function catchmentThemeColour(
  catchment: SyntheticCatchment, frame: CatchmentFrame, theme: CatchmentTheme, index: number,
): string {
  const cell = catchment.cells[index]
  if (theme === 'cover') return CATCHMENT_COVERS[cell.cover].colour
  const fraction = Math.max(0, Math.min(1, theme === 'elevation'
    ? (cell.elevation - catchment.bounds.min[2]) / (catchment.bounds.max[2] - catchment.bounds.min[2])
    : theme === 'slope' ? cell.slopeDegrees / 60 : theme === 'runoff' ? frame.runoffMm[index] / 48 : frame.soilFraction[index]))
  if (theme === 'elevation') return `hsl(${135 - 110 * fraction}, 35%, ${28 + 47 * fraction}%)`
  if (theme === 'slope') return `hsl(${55 - 55 * fraction}, 75%, ${65 - 25 * fraction}%)`
  return `hsl(${190 + 40 * fraction}, ${25 + 65 * fraction}%, ${85 - 55 * fraction}%)`
}
