import { deleteMyAccount } from './handler.ts';

Deno.serve((req) => deleteMyAccount(req));
