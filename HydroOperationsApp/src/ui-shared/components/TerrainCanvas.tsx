import { useEffect, useRef } from 'react'
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import type { TerrainMesh } from '../terrainModel'
import { catchmentThemeColour, type CatchmentFrame, type CatchmentTheme, type SyntheticCatchment } from '../syntheticCatchment'

export type CatchmentView = {
  frame: CatchmentFrame; theme: CatchmentTheme; showRain: boolean; selectedCell: number
}

function catchmentOverlay(scene: THREE.Scene, catchment: SyntheticCatchment) {
  const geometries: THREE.BufferGeometry[] = []
  const materials: THREE.Material[] = []
  const point = (index: number, lift = 5) => new THREE.Vector3().fromArray(catchment.positions, index * 3).add(new THREE.Vector3(0, lift, 0))
  const boundaryGeometry = new THREE.BufferGeometry()
  if (catchment.boundaryPositions) {
    const positions = catchment.boundaryPositions.slice()
    for (let at = 1; at < positions.length; at += 3) positions[at] += 5
    boundaryGeometry.setAttribute('position', new THREE.BufferAttribute(positions, 3))
  } else boundaryGeometry.setFromPoints(catchment.boundary.map(index => point(index)))
  const boundaryMaterial = new THREE.LineBasicMaterial({ color: '#ffe49a' })
  scene.add(new THREE.Line(boundaryGeometry, boundaryMaterial))
  const riverGeometry = new THREE.BufferGeometry()
  const riverSegments = catchment.riverNetwork
    ? catchment.riverNetwork.reaches.flatMap(reach => Array.from({ length: reach.positions.length / 3 - 1 }, (_, index) => ({
      cell: reach.cell, from: new THREE.Vector3().fromArray(reach.positions, index * 3).add(new THREE.Vector3(0, 6, 0)),
      to: new THREE.Vector3().fromArray(reach.positions, (index + 1) * 3).add(new THREE.Vector3(0, 6, 0)),
      colour: reach.kind === 'ElvelinjeFiktiv' ? '#da86f2' : reach.kind === 'InnsjøMidtlinje' ? '#5d8afa' : '#46c9ff',
    })))
    : catchment.streams.map(index => ({
      cell: index, from: point(index, 6), to: point(catchment.cells[index].receiver, 6), colour: '#46c9ff',
    }))
  const riverPositions = new Float32Array(riverSegments.length * 18)
  const riverColours = new Float32Array(riverPositions.length)
  riverSegments.forEach((segment, at) => {
    const colour = new THREE.Color(segment.colour)
    for (let vertex = 0; vertex < 6; vertex++) colour.toArray(riverColours, at * 18 + vertex * 3)
  })
  riverGeometry.setAttribute('position', new THREE.BufferAttribute(riverPositions, 3))
  riverGeometry.setAttribute('color', new THREE.BufferAttribute(riverColours, 3))
  const riverMaterial = new THREE.MeshBasicMaterial({
    vertexColors: true, side: THREE.DoubleSide, depthTest: !catchment.vertexCells,
  })
  const rivers = new THREE.Mesh(riverGeometry, riverMaterial)
  rivers.frustumCulled = false
  rivers.renderOrder = 1
  scene.add(rivers)
  const rainGeometry = new THREE.BufferGeometry()
  const rainCells = catchment.cells.flatMap((cell, index) => cell.areaM2 > 0 && index % 43 === 0 ? [index] : [])
  const rainPositions = new Float32Array(rainCells.length * 6)
  rainGeometry.setAttribute('position', new THREE.BufferAttribute(rainPositions, 3))
  const rainMaterial = new THREE.LineBasicMaterial({ color: '#91d9ff', transparent: true, opacity: 0.6 })
  const rain = new THREE.LineSegments(rainGeometry, rainMaterial)
  rain.frustumCulled = false
  scene.add(rain)
  const markerGeometry = new THREE.SphereGeometry(28, 12, 8)
  const outletMaterial = new THREE.MeshBasicMaterial({ color: '#ffd166' })
  const outlet = new THREE.Mesh(markerGeometry, outletMaterial)
  outlet.position.copy(point(catchment.outlet, 30))
  scene.add(outlet)
  const selectedMaterial = new THREE.MeshBasicMaterial({ color: '#ff71cc', wireframe: true, depthTest: false })
  const selected = new THREE.Mesh(markerGeometry, selectedMaterial)
  selected.renderOrder = 2
  scene.add(selected)
  geometries.push(boundaryGeometry, riverGeometry, rainGeometry, markerGeometry)
  materials.push(boundaryMaterial, riverMaterial, rainMaterial, outletMaterial, selectedMaterial)
  return {
    update(view: CatchmentView) {
      riverSegments.forEach(({ cell, from, to }, at) => {
        const width = 4 + Math.min(1, Math.log1p(view.frame.flowM3s[cell]) / Math.log1p(100)) * 30
        const length = Math.hypot(to.z - from.z, from.x - to.x) || 1
        const dx = (to.z - from.z) / length * width
        const dz = (from.x - to.x) / length * width
        riverPositions.set([
          from.x + dx, from.y, from.z + dz, from.x - dx, from.y, from.z - dz, to.x + dx, to.y, to.z + dz,
          from.x - dx, from.y, from.z - dz, to.x - dx, to.y, to.z - dz, to.x + dx, to.y, to.z + dz,
        ], at * 18)
      })
      riverGeometry.getAttribute('position').needsUpdate = true
      rain.visible = view.showRain && view.frame.rainfallMm > 0
      if (rain.visible) {
        rainCells.forEach((index, at) => {
          point(index, 30).toArray(rainPositions, at * 6)
          point(index, 30 + view.frame.rainfallMm * 18).toArray(rainPositions, at * 6 + 3)
        })
        rainGeometry.getAttribute('position').needsUpdate = true
      }
      selected.position.copy(point(view.selectedCell, 35))
    },
    dispose() { geometries.forEach(geometry => geometry.dispose()); materials.forEach(material => material.dispose()) },
  }
}

export function TerrainCanvas({ terrain, name, onError, catchment, view, onPick }: {
  terrain: TerrainMesh; name: string; onError: (message: string) => void
  catchment?: SyntheticCatchment; view?: CatchmentView; onPick?: (index: number) => void
}) {
  const host = useRef<HTMLDivElement>(null)
  const actions = useRef<{
    fit: () => void; wireframe: (enabled: boolean) => void; update?: (view: CatchmentView) => void
  }>({ fit: () => {}, wireframe: () => {} })

  useEffect(() => {
    const element = host.current
    if (!element) return
    let renderer: THREE.WebGLRenderer | undefined
    let controls: OrbitControls | undefined
    let observer: ResizeObserver | undefined
    let overlay: ReturnType<typeof catchmentOverlay> | undefined
    let removePicking: (() => void) | undefined
    const geometry = new THREE.BufferGeometry()
    const material = new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.95, side: THREE.DoubleSide })
    const contextLost = (event: Event) => {
      event.preventDefault()
      onError(catchment ? 'The 3D graphics context was lost. Use Retry synthetic viewer to restart.'
        : 'The 3D graphics context was lost. Re-import the terrain to retry.')
    }
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true })
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
      renderer.domElement.tabIndex = 0
      renderer.domElement.setAttribute('aria-label', `${name} terrain. Drag to orbit, scroll to zoom, right-drag or arrow keys to pan.${catchment ? ' Click terrain to inspect a synthetic cell.' : ''}`)
      renderer.domElement.addEventListener('webglcontextlost', contextLost)
      element.append(renderer.domElement)
      const scene = new THREE.Scene()
      scene.background = new THREE.Color('#102435')
      geometry.setAttribute('position', new THREE.BufferAttribute(terrain.positions, 3))
      geometry.setIndex(new THREE.BufferAttribute(terrain.indices, 1))
      geometry.computeVertexNormals()
      geometry.computeBoundingSphere()
      const colours = new Float32Array(terrain.positions.length)
      const heightRange = terrain.bounds.max[2] - terrain.bounds.min[2]
      const colour = new THREE.Color()
      for (let i = 0; i < terrain.positions.length; i += 3) {
        const height = heightRange ? terrain.positions[i + 1] / heightRange : 0.5
        colour.setHSL(0.35 - height * 0.25, 0.3, 0.25 + height * 0.45)
        colours[i] = colour.r
        colours[i + 1] = colour.g
        colours[i + 2] = colour.b
      }
      geometry.setAttribute('color', new THREE.BufferAttribute(colours, 3))
      const surface = new THREE.Mesh(geometry, material)
      scene.add(surface)
      if (catchment) overlay = catchmentOverlay(scene, catchment)
      scene.add(new THREE.HemisphereLight(0xffffff, 0x607080, 1.8))
      const sun = new THREE.DirectionalLight(0xffffff, 1.5)
      sun.position.set(-1, 3, 2)
      scene.add(sun)
      const radius = Math.max(geometry.boundingSphere?.radius ?? 1, 0.01)
      const center = geometry.boundingSphere?.center ?? new THREE.Vector3()
      const camera = new THREE.PerspectiveCamera(45, 1, radius / 10_000, radius * 100)
      controls = new OrbitControls(camera, renderer.domElement)
      controls.target.copy(center)
      controls.minDistance = radius * 0.01
      controls.maxDistance = radius * 20
      controls.listenToKeyEvents(renderer.domElement)
      const render = () => {
        try { renderer?.render(scene, camera) }
        catch (reason) {
          console.error('Terrain render failed.', reason)
          onError(catchment ? 'The synthetic terrain could not be rendered. Retry the viewer in a WebGL-capable browser.'
            : 'The terrain could not be rendered. Try a smaller mesh or a WebGL-capable browser.')
        }
      }
      const fit = () => {
        const distance = radius / Math.sin(THREE.MathUtils.degToRad(camera.fov / 2)) / Math.min(camera.aspect, 1) * (catchment ? 0.9 : 1.15)
        const direction = catchment ? new THREE.Vector3(0.6, 1.05, 1) : new THREE.Vector3(0, 0.85, 1)
        camera.position.copy(center).add(direction.normalize().multiplyScalar(distance))
        controls?.target.copy(center)
        controls?.update()
        render()
      }
      actions.current = {
        fit, wireframe: enabled => { material.wireframe = enabled; render() },
        update: next => {
          if (!catchment) return
          for (let index = 0; index < terrain.positions.length / 3; index++) {
            const cell = catchment.vertexCells?.[index] ?? index
            colour.set(cell < 0 ? '#78828b' : catchmentThemeColour(catchment, next.frame, next.theme, cell))
            colour.toArray(colours, index * 3)
          }
          geometry.getAttribute('color').needsUpdate = true
          overlay?.update(next)
          render()
        },
      }
      if (catchment && onPick) {
        const canvas = renderer.domElement
        const raycaster = new THREE.Raycaster()
        let start = new THREE.Vector2()
        const down = (event: PointerEvent) => { start = new THREE.Vector2(event.clientX, event.clientY) }
        const pick = (event: PointerEvent) => {
          if (event.button !== 0 || start.distanceTo(new THREE.Vector2(event.clientX, event.clientY)) > 5) return
          const rect = canvas.getBoundingClientRect()
          raycaster.setFromCamera(new THREE.Vector2(
            (event.clientX - rect.left) / rect.width * 2 - 1, -(event.clientY - rect.top) / rect.height * 2 + 1,
          ), camera)
          const hit = raycaster.intersectObject(surface)[0]
          if (!hit?.face) return
          const vertices = [hit.face.a, hit.face.b, hit.face.c]
          const closest = vertices.reduce((best, index) => new THREE.Vector3().fromArray(terrain.positions, index * 3).distanceToSquared(hit.point)
            < new THREE.Vector3().fromArray(terrain.positions, best * 3).distanceToSquared(hit.point) ? index : best)
          const cell = catchment.vertexCells?.[closest] ?? closest
          if (cell >= 0) onPick(cell)
        }
        canvas.addEventListener('pointerdown', down)
        canvas.addEventListener('pointerup', pick)
        removePicking = () => { canvas.removeEventListener('pointerdown', down); canvas.removeEventListener('pointerup', pick) }
      }
      controls.addEventListener('change', render)
      observer = new ResizeObserver(() => {
        const width = Math.max(element.clientWidth, 1)
        const height = Math.max(element.clientHeight, 1)
        renderer?.setSize(width, height)
        camera.aspect = width / height
        camera.updateProjectionMatrix()
        fit()
      })
      observer.observe(element)
    } catch (reason) {
      console.error('Terrain viewer initialization failed.', reason)
      onError(catchment ? 'The synthetic 3D viewer could not start. Use a WebGL-capable browser and retry the viewer.'
        : 'The 3D viewer could not start. Use a WebGL-capable browser and re-import the terrain.')
    }
    return () => {
      observer?.disconnect()
      controls?.dispose()
      removePicking?.()
      overlay?.dispose()
      geometry.dispose()
      material.dispose()
      renderer?.domElement.removeEventListener('webglcontextlost', contextLost)
      renderer?.dispose()
      renderer?.forceContextLoss()
      renderer?.domElement.remove()
      actions.current = { fit: () => {}, wireframe: () => {} }
    }
  }, [terrain, name, onError, catchment, onPick])

  useEffect(() => { if (view) actions.current.update?.(view) }, [view, terrain])

  return <section className="terrain-viewer" aria-label="Interactive terrain viewer">
    <div className="terrain-toolbar">
      <button type="button" onClick={() => actions.current.fit()}>Reset view</button>
      <label><input type="checkbox" onChange={event => actions.current.wireframe(event.target.checked)} />Wireframe</label>
      <span>{catchment?.vertexCells ? 'Reference UTM terrain · historical NN54 heights'
        : catchment ? 'Invented local coordinates' : 'North is away from the initial camera'} · vertical scale 1:1</span>
    </div>
    <div className="terrain-stage" ref={host} />
    <p className="terrain-controls">Drag to orbit · scroll to zoom · right-drag to pan. Focus the canvas and use arrow keys to pan. {catchment
      ? catchment.vertexCells
        ? 'Click coloured terrain to inspect a modeled response area. Grey: excluded/unresolved terrain. Gold: reference rectangle / NVE lake-network exit. Pink: selection. Cyan: NVE rivers/streams. Blue: NVE lake centerlines. Purple: NVE fictitious links. Source lines are draped over historical terrain and drawn above it for visibility; widths encode synthetic routed flow, not river width. Rain columns show intensity, not water depth.'
        : 'Click a cell to inspect it. Gold: boundary / outlet. Pink: selected cell. Cyan: drainage channels; width increases with routed flow (illustrative, not river width). Rain columns show intensity, not water depth.'
      : 'Colours show relative elevation, not land cover.'}</p>
  </section>
}
