// Loopback Edge runtime for the Settings account-deletion browser journey.
//
// REAL: the production export-my-data / delete-my-account handlers (unmodified),
//   run under Deno against the disposable local Supabase Auth + PostgREST.
// FIXTURE: the thin router below (the Supabase edge-runtime container is not used
//   so the run needs no extra image) and a fault switch that only changes the
//   BACKEND_URL the real handler dials. Pointing it at a closed port makes the
//   handler's own purge fetch fail, so the failure path exercised in the browser is
//   the production error path, not a mocked response.
import { deleteMyAccount } from '../../../supabase/functions/delete-my-account/handler.ts';
import { exportMyData } from '../../../supabase/functions/export-my-data/handler.ts';

const port = Number(Deno.env.get('EDGE_PORT'));
const realBackend = Deno.env.get('BACKEND_URL') ?? '';
// ponytail: port 9 (discard) on loopback is closed locally; connection refused is the fault.
const deadBackend = 'http://127.0.0.1:9';
if (!port || !realBackend) throw new Error('EDGE_PORT and BACKEND_URL are required');

let backendUrl = realBackend;

Deno.serve({ hostname: '127.0.0.1', port }, (req) => {
  const name = new URL(req.url).pathname.split('/').filter(Boolean).pop();
  if (name === 'delete-my-account') return deleteMyAccount(req, { backendUrl });
  if (name === 'export-my-data') return exportMyData(req);
  if (name === '__backend-down') { backendUrl = deadBackend; return new Response('down'); }
  if (name === '__backend-up') { backendUrl = realBackend; return new Response('up'); }
  return new Response('not found', { status: 404 });
});
