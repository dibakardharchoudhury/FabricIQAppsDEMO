import { CATCHMENT_COVERS, type CatchmentCell, type SyntheticCatchment } from './syntheticCatchment'
import type { ImportedTerrain } from './terrainModel'

export const LAUVASTOLVATNET_MODEL_HASH = 'bb75575497cc2f4e03b1f9a928d4761c1508b07e4cf2f0047bdf295a0d0da443'
export const NVE_RIVERS_HASH = '1426c1c32eb2227126171a7e2cc842fa4049043384f7d2609f69936c94ec5d1b'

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
  const vertexCells = values(data.vertexCells)
  const descending = indices(data.descending)
  const streams = indices(data.streams)
  const outlet = data.outlet
  const routing = record(data.routing)
  const rejected = record(routing.rejected)
  const finite = (value: unknown): number => {
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) throw new Error('Invalid NVE validation data.')
    return value
  }
  if (routing.kind !== 'nve-elvis' || routing.sourceSha256 !== NVE_RIVERS_HASH
    || routing.lakeId !== 1885 || routing.sourceReaches !== 2001 || routing.captureMetres !== 50
    || !Array.isArray(data.rivers) || data.rivers.length === 0 || data.rivers.length > cells.length) {
    throw new Error('Missing or mismatched NVE river provenance.')
  }
  const reaches = data.rivers.map(value => {
    const river = record(value)
    const positions = values(river.positions)
    if (typeof river.cell !== 'number' || !Number.isInteger(river.cell) || river.cell < 0 || river.cell >= cells.length
      || typeof river.objectId !== 'number' || !Number.isInteger(river.objectId) || river.objectId <= 0
      || typeof river.reachId !== 'string' || !/^\d{9}$/.test(river.reachId)
      || typeof river.kind !== 'string' || !['ElvBekk', 'ElvBekkMidtlinje', 'InnsjøMidtlinje', 'ElvelinjeFiktiv'].includes(river.kind)
      || typeof river.dropM !== 'number' || !Number.isFinite(river.dropM) || river.dropM < -10
      || positions.length < 6 || positions.length % 3 || positions.length > 100_000) {
      throw new Error('Invalid NVE river geometry or direction.')
    }
    return { cell: river.cell, objectId: river.objectId, reachId: river.reachId, kind: river.kind,
      positions: Float32Array.from(positions), dropM: river.dropM }
  })
  const riverCells = new Map(reaches.map(reach => [reach.cell, reach]))
  if (riverCells.size !== reaches.length || new Set(reaches.map(reach => reach.objectId)).size !== reaches.length
    || routing.connectedReaches !== reaches.length || streams.length !== reaches.length
    || new Set(streams).size !== reaches.length || streams.some(index => !riverCells.has(index))
    || routing.terrainDirectionChecks !== reaches.filter(reach => reach.dropM > 10).length) {
    throw new Error('NVE reach identities and validation counts do not match.')
  }
  if (positions.length !== cells.length * 3 || vertexCells.length !== terrain.positions.length / 3
    || vertexCells.some(index => !Number.isInteger(index) || index < -1 || index >= cells.length || riverCells.has(index))
    || boundaryPositions.length < 12 || boundaryPositions.length % 3
    || descending.length !== cells.length || new Set(descending).size !== cells.length
    || typeof outlet !== 'number' || !Number.isInteger(outlet) || outlet < 0 || outlet >= cells.length) {
    throw new Error('Reference geometry and routing dimensions do not match.')
  }
  const order = new Map(descending.map((index, at) => [index, at]))
  cells.forEach((cell, index) => {
    if ((riverCells.has(index) ? cell.areaM2 !== 0 : cell.areaM2 <= 0)
      || cell.travelHours <= 0 || cell.slopeDegrees < 0 || cell.slopeDegrees > 90
      || (index === outlet ? cell.receiver !== -1
        : !Number.isInteger(cell.receiver) || cell.receiver < 0 || cell.receiver >= cells.length
          || order.get(cell.receiver)! <= order.get(index)!)) {
      throw new Error('Invalid or cyclic NVE drainage model.')
    }
  })
  if (!riverCells.has(outlet)) throw new Error('The outlet must be an NVE reach.')
  for (const river of reaches) {
    const receiver = cells[river.cell].receiver
    if (receiver < 0) continue
    const next = riverCells.get(receiver)
    if (!next || Math.hypot(
      river.positions.at(-3)! - next.positions[0], river.positions.at(-1)! - next.positions[2],
    ) > 0.002) throw new Error('Disconnected NVE river endpoints; synthetic bridges are not allowed.')
  }
  const contributing = cells.map(cell => cell.areaM2)
  for (const index of descending) {
    if (Math.abs(contributing[index] - cells[index].contributingM2) > 0.01) {
      throw new Error('NVE contributing areas do not balance.')
    }
    const receiver = cells[index].receiver
    if (receiver >= 0) contributing[receiver] += contributing[index]
  }
  const coverAreaM2 = { forest: 0, grass: 0, wetland: 0, rock: 0, water: 0 }
  for (const cell of cells) coverAreaM2[cell.cover] += cell.areaM2
  const areaM2 = cells.reduce((sum, cell) => sum + cell.areaM2, 0)
  if (typeof data.areaM2 !== 'number' || Math.abs(areaM2 - data.areaM2) > 0.01
    || Math.abs(cells[outlet].contributingM2 - areaM2) > 0.01
    || Math.abs(finite(routing.referenceAreaM2) - 139_435_458.3393) > 1
    || Math.abs(finite(routing.referenceAreaM2) - finite(routing.excludedAreaM2) - areaM2) > 0.01) {
    throw new Error('Reference control areas do not balance.')
  }
  return {
    ...terrain, positions: Float32Array.from(positions), indices: new Uint32Array(),
    cells, descending, outlet, areaM2, coverAreaM2, streams, boundary: [],
    boundaryPositions: Float32Array.from(boundaryPositions), vertexCells: Int32Array.from(vertexCells),
    riverNetwork: {
      sourceSha256: NVE_RIVERS_HASH, sourceReaches: 2001, connectedReaches: reaches.length,
      terrainDirectionChecks: finite(routing.terrainDirectionChecks),
      referenceAreaM2: finite(routing.referenceAreaM2), excludedAreaM2: finite(routing.excludedAreaM2), captureMetres: 50,
      rejected: { outsideTerrain: finite(rejected.outsideTerrain), uphillOver10m: finite(rejected.uphillOver10m) },
      reaches,
    },
  }
}
