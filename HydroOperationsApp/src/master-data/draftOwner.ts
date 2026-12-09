import type { Auth } from '@microsoft/rayfin-auth'

export async function draftOwner(auth: Pick<Auth, 'getSession' | 'hasRefreshToken' | 'refreshSession'>): Promise<string> {
  const session = auth.getSession()
  if (!session.isAuthenticated || !session.user) throw new Error('Sign in before saving a draft.')
  if (!auth.hasRefreshToken()) throw new Error('Reconnect to Fabric to establish a refreshable session before saving a private draft.')
  // The public session ID may strip the managed subject path. Never use it as claims.sub.
  const { accessToken } = await auth.refreshSession()
  const parts = accessToken.split('.')
  if (parts.length !== 3 || !/^[A-Za-z0-9_-]+$/.test(parts[1])) throw new Error('Draft session has an invalid subject token. Reconnect to Fabric.')
  let claims: unknown
  try {
    claims = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(
      Uint8Array.from(atob(parts[1].replaceAll('-', '+').replaceAll('_', '/')), character => character.charCodeAt(0)),
    ))
  } catch {
    throw new Error('Draft session has an unreadable subject token. Reconnect to Fabric.')
  }
  if (!claims || typeof claims !== 'object' || !('sub' in claims) || typeof claims.sub !== 'string' || !claims.sub.trim()) {
    throw new Error('Draft session has no subject. Reconnect to Fabric.')
  }
  if (auth.getSession().user?.id !== session.user.id) throw new Error('Signed-in identity changed. Reconnect before saving a draft.')
  // This is row metadata only; the database still validates equality with its signed claims.sub.
  return claims.sub
}
