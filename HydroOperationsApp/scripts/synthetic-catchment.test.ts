import assert from 'node:assert/strict'
import test from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import {
  CATCHMENT_COVERS, catchmentThemeColour, createSyntheticCatchment, simulateCatchment,
  type CatchmentCell,
} from '../src/ui-shared/syntheticCatchment.ts'
import { SyntheticCatchmentDemo } from '../src/ui-shared/components/SyntheticCatchmentDemo.tsx'
import { parseRasputinPly, parseTerrainManifest } from '../src/ui-shared/terrainModel.ts'
import { LAUVASTOLVATNET_MODEL_HASH, parseLauvastolvatnetModel } from '../src/ui-shared/lauvastolvatnet.ts'

const basin = createSyntheticCatchment()
const close = (actual: number, expected: number, tolerance = 1e-8) =>
  assert.ok(Math.abs(actual - expected) <= tolerance * Math.max(1, Math.abs(expected)), `${actual} != ${expected}`)

test('constructed mesh is deterministic, has one downhill outlet and no disconnected or cyclic drainage', () => {
  assert.deepEqual(createSyntheticCatchment().positions, basin.positions)
  assert.equal(basin.indices.length % 3, 0)
  for (const index of basin.indices) assert.ok(index < basin.cells.length)
  assert.equal(basin.boundary[0], basin.boundary.at(-1))
  const sinks = basin.cells.flatMap((cell, index) => cell.receiver < 0 ? [index] : [])
  assert.deepEqual(sinks, [basin.outlet])
  basin.cells.forEach((cell, index) => {
    assert.ok(cell.areaM2 > 0 && cell.slopeDegrees >= 0 && cell.slopeDegrees <= 90)
    if (cell.receiver >= 0) assert.ok(basin.cells[cell.receiver].elevation < cell.elevation)
    let receiver = index
    let steps = 0
    while (receiver !== basin.outlet && steps++ < basin.cells.length) receiver = basin.cells[receiver].receiver
    assert.equal(receiver, basin.outlet)
    assert.ok(steps < basin.cells.length)
  })
  for (const index of basin.streams) {
    assert.ok(basin.cells[index].receiver >= 0)
    assert.ok(basin.cells[index].contributingM2 >= basin.cells[index].areaM2)
  }
})

test('control areas and cover fractions equal polygon plan area, not sloping terrain area', () => {
  let twiceArea = 0
  for (let at = 0; at < basin.boundary.length - 1; at++) {
    const a = basin.boundary[at] * 3
    const b = basin.boundary[at + 1] * 3
    twiceArea += basin.positions[a] * basin.positions[b + 2] - basin.positions[b] * basin.positions[a + 2]
  }
  close(basin.areaM2, Math.abs(twiceArea) / 2)
  close(basin.cells[basin.outlet].contributingM2, basin.areaM2)
  close(Object.values(basin.coverAreaM2).reduce((sum, area) => sum + area, 0), basin.areaM2)
  for (const [cover, area] of Object.entries(basin.coverAreaM2)) assert.ok(cover === 'water' ? area === 0 : area > 0)
})

test('hourly cascade conserves water across storm, dry recession and saturation extremes', () => {
  for (const [rain, wetness] of [[1, 0.45], [3, 1], [0, 0], [0, 1]]) {
    const simulation = simulateCatchment(basin, rain, wetness)
    assert.equal(simulation.frames.length, 73)
    for (const frame of simulation.frames) {
      close(frame.rainfallTotalM3 + simulation.initialStorageM3,
        frame.outletTotalM3 + frame.drainageTotalM3 + frame.soilStorageM3 + frame.routingStorageM3)
      close(frame.balanceErrorM3, 0, 1e-6)
      assert.ok(frame.outletFlowM3s >= 0 && frame.routingStorageM3 >= 0)
      for (let index = 0; index < basin.cells.length; index++) {
        assert.ok(Number.isFinite(frame.flowM3s[index]) && frame.flowM3s[index] >= 0)
        assert.ok(frame.soilFraction[index] >= 0 && frame.soilFraction[index] <= 1)
        assert.ok(frame.runoffMm[index] >= 0 && frame.runoffMm[index] <= frame.rainfallMm + 1e-5)
      }
    }
    close(simulation.frames[72].rainfallTotalM3, 86 * rain * basin.areaM2 / 1000)
    close(simulation.frames[72].outletTotalM3,
      simulation.frames.reduce((sum, frame) => sum + frame.outletFlowM3s * 3600, 0))
    if (rain === 0) {
      assert.equal(simulation.peakFlowM3s, 0)
      assert.equal(simulation.frames[72].outletTotalM3, 0)
    } else {
      assert.ok(simulation.peakFlowM3s > 0)
      assert.ok(simulation.frames[72].outletFlowM3s < simulation.peakFlowM3s / 100)
      close(simulation.peakFlowM3s, simulation.frames[simulation.peakHour].outletFlowM3s)
    }
  }
  const drySoil = simulateCatchment(basin, 1, 0)
  const wetSoil = simulateCatchment(basin, 1, 1)
  assert.ok(wetSoil.frames[72].outletTotalM3 > drySoil.frames[72].outletTotalM3)
})

test('changing scenario leaves earlier frames intact and updates colour encodings and runoff', () => {
  const normal = simulateCatchment(basin)
  const before = normal.frames[10].flowM3s.slice()
  const heavy = simulateCatchment(basin, 3, 0.9)
  assert.deepEqual(normal.frames[10].flowM3s, before)
  assert.ok(heavy.peakFlowM3s > normal.peakFlowM3s)
  const index = basin.cells.findIndex(cell => cell.cover === 'forest')
  assert.equal(catchmentThemeColour(basin, normal.frames[0], 'cover', index), CATCHMENT_COVERS.forest.colour)
  assert.notEqual(catchmentThemeColour(basin, normal.frames[0], 'runoff', index),
    catchmentThemeColour(basin, heavy.frames[9], 'runoff', index))
  for (const invalid of [-1, 3.01, NaN, Infinity]) assert.throws(() => simulateCatchment(basin, invalid), /rainfall scale/)
  for (const invalid of [-1, 1.01, NaN, Infinity]) assert.throws(() => simulateCatchment(basin, 1, invalid), /soil saturation/)
})

test('demo exposes synthetic provenance, time controls, cell inspection and water-balance limitations without uploads', () => {
  const html = renderToStaticMarkup(createElement(SyntheticCatchmentDemo))
  for (const text of ['Entirely synthetic', 'not a Rasputin run', 'Simulation hour',
    'Hourly runoff', 'Soil saturation', 'Inspect synthetic terrain', 'Balance residual',
    'No snow, glacier melt', 'Play simulation', 'hourly mean outlet flow']) {
    assert.ok(html.toLowerCase().includes(text.toLowerCase()), `Missing ${text}`)
  }
  assert.ok(!html.includes('type="file"'))
})

const referenceMesh = readFileSync(new URL('../src/assets/terrain/lauvastolvatnet.ply', import.meta.url))
const referenceManifest = parseTerrainManifest(readFileSync(new URL('../src/assets/terrain/lauvastolvatnet.json', import.meta.url), 'utf8'))
const referenceText = readFileSync(new URL('../src/assets/terrain/lauvastolvatnet.model.json', import.meta.url), 'utf8')
const referenceTerrain = {
  ...parseRasputinPly(referenceMesh.buffer.slice(referenceMesh.byteOffset, referenceMesh.byteOffset + referenceMesh.byteLength)),
  manifest: referenceManifest, fileName: 'lauvastolvatnet.ply',
}

test('Lauvastølvatnet reference and routing assets are hash-bound, area conserving and bounded', () => {
  assert.equal(createHash('sha256').update(referenceMesh).digest('hex'), referenceManifest.meshSha256)
  assert.equal(createHash('sha256').update(referenceText).digest('hex'), LAUVASTOLVATNET_MODEL_HASH)
  const model = parseLauvastolvatnetModel(referenceText, referenceTerrain)
  assert.equal(referenceTerrain.positions.length / 3, 97_642)
  assert.ok(model.vertexCells?.length === 97_642)
  assert.ok(model.riverNetwork)
  close(model.riverNetwork.referenceAreaM2, 139.435458e6, 1e-8)
  assert.ok(model.areaM2 > 0 && model.areaM2 < model.riverNetwork.referenceAreaM2)
  close(model.areaM2 + model.riverNetwork.excludedAreaM2, model.riverNetwork.referenceAreaM2)
  assert.ok(model.vertexCells?.includes(-1), 'Unresolved terrain must not be forced into the network')
  assert.equal(model.riverNetwork.reaches.length, model.streams.length)
  assert.ok(model.riverNetwork.reaches.some(reach => reach.positions.length > 6), 'Render real polylines, not straight control-cell links')
  assert.ok(model.riverNetwork.reaches.some(reach => reach.kind === 'InnsjøMidtlinje'))
  assert.ok(model.riverNetwork.reaches.some(reach => reach.kind === 'ElvelinjeFiktiv'))
  for (const reach of model.riverNetwork.reaches) assert.equal(model.cells[reach.cell].areaM2, 0, 'Channel rainfall area must not be counted twice')
  close(Object.values(model.coverAreaM2).reduce((sum, area) => sum + area, 0), model.areaM2)
  assert.ok(model.coverAreaM2.water > 0)
  for (const [rain, wetness] of [[1, 0.45], [3, 1], [0, 0]]) {
    const simulation = simulateCatchment(model, rain, wetness)
    for (const frame of simulation.frames) close(frame.balanceErrorM3, 0, 1e-5)
    close(simulation.frames[72].rainfallTotalM3, 86 * rain * model.areaM2 / 1000)
    assert.ok(rain ? simulation.peakFlowM3s > 0 : simulation.peakFlowM3s === 0)
  }
  const html = renderToStaticMarkup(createElement(SyntheticCatchmentDemo, { reference: { terrain: referenceTerrain, catchment: model } }))
  for (const text of ['Lauvastølvatnet demonstration', 'NOT a delineated', 'NVE ELVIS',
    'NN54', 'not a surveyed control structure', 'dominant AR50', 'not exact triangle fractions', 'not calibrated',
    'Grey terrain is excluded', 'insufficient fall', '111.22', '28.21', 'lake centerlines', 'fictitious links']) {
    assert.ok(html.toLowerCase().includes(text.toLowerCase()), `Missing reference caveat ${text}`)
  }
  assert.ok(!html.includes('Invented terrain, land cover'))
})

test('reference decoder rejects mismatched geometry, unsafe routing, missing cover and broken water balance', () => {
  type StoredModel = {
    meshSha256: string; vertexCells: number[]; positions: number[]; cells: CatchmentCell[]; descending: number[]
    rivers: { cell: number; positions: number[]; dropM: number }[]
    routing: { sourceSha256: string; excludedAreaM2: number; terrainDirectionChecks: number }
  }
  const change = (mutate: (model: StoredModel) => void) => {
    const value: StoredModel = JSON.parse(referenceText)
    mutate(value)
    assert.throws(() => parseLauvastolvatnetModel(JSON.stringify(value), referenceTerrain))
  }
  change(model => { model.meshSha256 = '0'.repeat(64) })
  change(model => { model.vertexCells.pop() })
  change(model => { model.vertexCells[0] = model.cells.length })
  change(model => { model.positions.pop() })
  change(model => { model.cells[0].cover = 'unknown' })
  change(model => { model.cells[0].receiver = 0 })
  change(model => { model.cells[0].areaM2 = -1 })
  change(model => { model.cells[0].areaM2 += 100 })
  change(model => { model.descending[0] = model.descending[1] })
  change(model => { model.vertexCells[0] = -2 })
  change(model => { model.routing.sourceSha256 = '0'.repeat(64) })
  change(model => { model.routing.excludedAreaM2 = 0 })
  change(model => { model.routing.terrainDirectionChecks++ })
  change(model => { model.rivers[0].dropM = -11 })
  change(model => { model.rivers[0].cell = model.rivers[1].cell })
  change(model => { model.rivers.pop() })
  change(model => { model.rivers[0].positions[0] += 100 })
  change(model => { model.cells[model.descending[0]].contributingM2 += 100 })
})
