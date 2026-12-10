import { useEffect, useState } from 'react'
import meshUrl from '../../assets/terrain/lauvastolvatnet.ply?url'
import metadataUrl from '../../assets/terrain/lauvastolvatnet.json?url'
import modelUrl from '../../assets/terrain/lauvastolvatnet.model.json?url'
import { importTerrain } from '../terrainImport'
import { MAX_MANIFEST_BYTES, MAX_TERRAIN_BYTES, verifyTerrainHash } from '../terrainModel'
import { LAUVASTOLVATNET_MODEL_HASH, parseLauvastolvatnetModel } from '../lauvastolvatnet'
import { SyntheticCatchmentDemo, type ReferenceCatchment } from './SyntheticCatchmentDemo'

export function LauvastolvatnetDemo() {
  const [reference, setReference] = useState<ReferenceCatchment>()
  const [error, setError] = useState<string>()
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    const read = async (url: string, maximumBytes: number) => {
      const response = await fetch(url, { signal: controller.signal, cache: 'no-store' })
      if (!response.ok) throw new Error(`Lauvastølvatnet reference download failed: HTTP ${response.status}.`)
      const blob = await response.blob()
      if (!blob.size || blob.size > maximumBytes) throw new Error('Reference file is empty or exceeds its size limit.')
      return blob
    }
    void (async () => {
      try {
        const [mesh, metadata, model] = await Promise.all([
          read(meshUrl, MAX_TERRAIN_BYTES), read(metadataUrl, MAX_MANIFEST_BYTES), read(modelUrl, 2 * 1024 * 1024),
        ])
        const terrain = await importTerrain(new File([mesh], 'lauvastolvatnet.ply'),
          new File([metadata], 'lauvastolvatnet.json'), controller.signal)
        const bytes = await model.arrayBuffer()
        await verifyTerrainHash(bytes, LAUVASTOLVATNET_MODEL_HASH)
        const catchment = parseLauvastolvatnetModel(new TextDecoder().decode(bytes), terrain)
        if (!controller.signal.aborted) setReference({ terrain, catchment })
      } catch (reason) {
        if (!controller.signal.aborted) {
          controller.abort()
          console.error('Lauvastølvatnet reference failed.', reason)
          setReference(undefined)
          setError(reason instanceof Error ? reason.message : 'Lauvastølvatnet reference failed.')
        }
      }
    })()
    return () => controller.abort()
  }, [revision])
  if (error) return <section className="terrain-error" role="alert">
    <h2>Lauvastølvatnet could not be loaded</h2><p>{error}</p>
    <button type="button" onClick={() => { setError(undefined); setReference(undefined); setRevision(value => value + 1) }}>Retry reference terrain</button>
  </section>
  if (!reference) return <section className="terrain-metadata" role="status">Loading and verifying Lauvastølvatnet reference terrain and assumed simulation model...</section>
  return <SyntheticCatchmentDemo reference={reference} />
}
