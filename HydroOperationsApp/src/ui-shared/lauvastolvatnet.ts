import { CATCHMENT_COVERS, type CatchmentCell, type SyntheticCatchment } from './syntheticCatchment'
import type { ImportedTerrain } from './terrainModel'

export const LAUVASTOLVATNET_MODEL_HASH = '9ed6342055acbc2104ce3f843e4dd131f89fe1db7045bfe1b140ea9c4b20e737'

export function parseLauvastolvatnetModel(text: string, terrain: ImportedTerrain): SyntheticCatchment {
  const record = (value: unknown): Record<string, unknown> => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid reference model object.')
    return value as Record<string, unknown>
  }
  const values = (value: unknown): number[] => {
    if (!Array.isArray(value) || !value.every(entry => typeof entry === 'number' && Number.isFinite(entry))) {
      throw new Error('Invalid numeric reference model data.')
    }
    return value
  }
  const data = record(JSON.parse(text))
  if (data.meshSha256 !== terrain.manifest.meshSha256 || !Array.isArray(data.cells) || data.cells.length < 2 || data.cells.length > 2000) {
    throw new Error('Reference routing model does not match the terrain.')
  }
  const cells: CatchmentCell[] = data.cells.map(value => {
    const cell = record(value)
    if (typeof cell.cover !== 'string' || !Object.hasOwn(CATCHMENT_COVERS, cell.cover)) throw new Error('Unknown reference land-cover group.')
    for (const key of ['areaM2', 'elevation', 'slopeDegrees', 'contributingM2', 'travelHours', 'receiver']) {
      if (typeof cell[key] !== 'number' || !Number.isFinite(cell[key])) throw new Error('Invalid reference control cell.')
    }
    // All scalar fields have been checked; cover membership is checked above.
    return cell as CatchmentCell
  })
  const indices = (value: unknown, length = cells.length) => {
    const entries = values(value)
    if (entries.some(index => !Number.isInteger(index) || index < 0 || index >= length)) throw new Error('Invalid reference cell index.')
    return entries
  }
  const positions = values(data.positions)
  const boundaryPositions = values(data.boundaryPositions)
  const vertexCells = indices(data.vertexCells)
  const descending = indices(data.descending)
  const streams = indices(data.streams)
  const outlet = data.outlet
  if (positions.length !== cells.length * 3 || vertexCells.length !== terrain.positions.length / 3
    || boundaryPositions.length < 12 || boundaryPositions.length % 3
    || descending.length !== cells.length || new Set(descending).size !== cells.length
    || typeof outlet !== 'number' || !Number.isInteger(outlet) || outlet < 0 || outlet >= cells.length) {
    throw new Error('Reference geometry and routing dimensions do not match.')
  }
  const order = new Map(descending.map((index, at) => [index, at]))
  cells.forEach((cell, index) => {
    if (cell.areaM2 <= 0 || cell.travelHours <= 0 || cell.slopeDegrees < 0 || cell.slopeDegrees > 90
      || (index === outlet ? cell.receiver !== -1
        : !Number.isInteger(cell.receiver) || cell.receiver < 0 || cell.receiver >= cells.length
          || order.get(cell.receiver)! <= order.get(index)!)) {
      throw new Error('Invalid or cyclic assumed drainage model.')
    }
  })
  const coverAreaM2 = { forest: 0, grass: 0, wetland: 0, rock: 0, water: 0 }
  for (const cell of cells) coverAreaM2[cell.cover] += cell.areaM2
  const areaM2 = cells.reduce((sum, cell) => sum + cell.areaM2, 0)
  if (typeof data.areaM2 !== 'number' || Math.abs(areaM2 - data.areaM2) > 0.01
    || Math.abs(cells[outlet].contributingM2 - areaM2) > 0.01) throw new Error('Reference control areas do not balance.')
  return {
    ...terrain, positions: Float32Array.from(positions), indices: new Uint32Array(),
    cells, descending, outlet, areaM2, coverAreaM2, streams, boundary: [],
    boundaryPositions: Float32Array.from(boundaryPositions), vertexCells: Uint32Array.from(vertexCells),
  }
}
