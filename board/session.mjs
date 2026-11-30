// A child Codex process may inherit its launching Claude session's marker.
// One identity must govern claims, notes and the git floor; never accept all markers.
export const currentSession = (env = process.env) => env.MASTER_PLAN_SESSION || env.CODEX_THREAD_ID || env.CLAUDE_CODE_SESSION_ID || null;

// An unbound record reserves a folder; standing in it never grants ownership.
export const ownsClaim = (claim, session = currentSession()) => Boolean(session && claim?.session && claim.session === session);

export function claimingSession({ self = false, requested = null, env = process.env } = {}) {
  const session = currentSession(env);
  if (!session) throw Error('No calling session marker is available. Claim from the agent session itself; do not claim on its behalf.');
  if (requested && requested !== session) throw Error('A claim can bind only this calling session. The other agent must claim for itself.');
  if (!self && !requested) throw Error('An owner name is only a label, not another agent identity. Use claim --self --owner <your label> from the owning session; never claim on behalf of another agent.');
  return session;
}
