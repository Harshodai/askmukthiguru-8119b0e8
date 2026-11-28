import { createHmac, randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';

const restUrl = process.env.TENANT_HISTORY_REST_URL;
const signingKey = process.env.TENANT_HISTORY_FIXTURE_SECRET;
const owner = '81818181-1111-4111-8111-111111111111';

test('same-account token rotation isolates persisted conversation history', async ({
  page,
  request,
  baseURL,
}) => {
  test.skip(!restUrl || !signingKey, 'Requires the disposable tenant-history PostgREST fixture.');
  test.setTimeout(90_000);
  const rest = new URL(restUrl!);
  if (rest.protocol !== 'http:' || rest.hostname !== '127.0.0.1' || rest.pathname !== '/') {
    throw new Error('Tenant-history tests require a loopback fixture origin.');
  }
  const appOrigin = new URL(baseURL!).origin;
  const storageKey = `sb-${rest.hostname.split('.')[0]}-auth-token`;
  const user = {
    id: owner,
    email: 'tenant-history-fixture@gmail.com',
    role: 'authenticated',
    aud: 'authenticated',
    app_metadata: {},
    user_metadata: {},
    created_at: '2026-01-01T00:00:00Z',
  };

  function sessionFor(tenantId: string) {
    const expiresAt = Math.floor(Date.now() / 1000) + 600;
    const segment = (value: unknown) => Buffer.from(JSON.stringify(value)).toString('base64url');
    const claims = { sub: owner, role: 'authenticated', tenant_id: tenantId, exp: expiresAt };
    const payload = `${segment({ typ: 'JWT', alg: 'HS256' })}.${segment(claims)}`;
    const signature = createHmac('sha256', signingKey!).update(payload).digest('base64url');
    return {
      access_token: `${payload}.${signature}`,
      expires_at: expiresAt,
      expires_in: 600,
      refresh_token: randomUUID(),
      token_type: 'bearer',
      user,
    };
  }

  const alphaTenant = `browser-alpha-${randomUUID()}`;
  const betaTenant = `browser-beta-${randomUUID()}`;
  const alpha = sessionFor(alphaTenant);
  const beta = sessionFor(betaTenant);
  const alphaMessage = 'Quiet reflection from the first workspace';
  const betaMessage = 'Daily attention from the second workspace';
  const headersFor = (token: string) => ({
    Authorization: `Bearer ${token}`,
    Prefer: 'return=representation',
  });
  const anonymous = await request.get(new URL('conversations', rest).href);
  expect([401, 403]).toContain(anonymous.status());

  async function seed(token: string, content: string) {
    const id = randomUUID();
    const headers = headersFor(token);
    const conversation = await request.post(new URL('conversations', rest).href, {
      headers,
      data: { id, user_id: owner, title: content },
    });
    expect(conversation.status(), await conversation.text()).toBe(201);
    const message = await request.post(new URL('chat_messages', rest).href, {
      headers,
      data: { conversation_id: id, role: 'user', content },
    });
    expect(message.status(), await message.text()).toBe(201);
    return id;
  }

  const alphaId = await seed(alpha.access_token, alphaMessage);
  const betaId = await seed(beta.access_token, betaMessage);
  await page.addInitScript(({ key, session }) => {
    localStorage.setItem(key, JSON.stringify(session));
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    localStorage.setItem('askmukthiguru_tour_completed', '1');
    localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    localStorage.setItem('askmukthiguru_onboarded', '1');
  }, { key: storageKey, session: alpha });

  let signalBetaRead!: () => void;
  const betaRead = new Promise<void>((resolve) => { signalBetaRead = resolve; });
  let releaseBetaRead!: () => void;
  const betaResponseGate = new Promise<void>((resolve) => { releaseBetaRead = resolve; });
  let deferBeta = true;
  const returnedIds = new Map<string, string[]>();

  await page.route('**/*', async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin === rest.origin) {
      if (url.pathname === '/auth/v1/user') {
        return route.fulfill({ json: user, headers: { 'Access-Control-Allow-Origin': appOrigin } });
      }
      if (!/^\/rest\/v1\/(conversations|chat_messages)$/.test(url.pathname)) {
        return route.fulfill({ status: 404 });
      }
      const response = await route.fetch({
        url: new URL(`${url.pathname.replace('/rest/v1/', '')}${url.search}`, rest).href,
      });
      const token = req.headers().authorization;
      if (req.method() === 'GET' && url.pathname.endsWith('/conversations')) {
        expect(response.ok()).toBe(true);
        returnedIds.set(token, (await response.json()).map((row: { id: string }) => row.id));
      }
      if (deferBeta && req.method() === 'GET' && url.pathname.endsWith('/chat_messages')
        && token === `Bearer ${beta.access_token}`) {
        signalBetaRead();
        await betaResponseGate;
      }
      return route.fulfill({
        response,
        headers: { ...response.headers(), 'Access-Control-Allow-Origin': appOrigin },
      });
    }
    if (url.origin === appOrigin && !url.pathname.startsWith('/api/')) return route.continue();
    return route.fulfill({ status: 404 });
  });

  async function rotate(session: ReturnType<typeof sessionFor>) {
    await page.evaluate(({ key, value }) => {
      localStorage.setItem(key, JSON.stringify(value));
      const channel = new BroadcastChannel(key);
      channel.postMessage({ event: 'TOKEN_REFRESHED', session: value });
      channel.close();
    }, { key: storageKey, value: session });
  }

  await page.goto('/chat');
  const first = page.getByText(alphaMessage, { exact: true });
  const second = page.getByText(betaMessage, { exact: true });
  await expect(page.getByTestId('conversation-item').getByText(alphaMessage)).toBeVisible({
    timeout: 20_000,
  });
  await expect(second).toHaveCount(0);
  expect(returnedIds.get(`Bearer ${alpha.access_token}`)).toEqual([alphaId]);

  await rotate(beta);
  let lateResponse: ReturnType<typeof page.waitForResponse> | undefined;
  try {
    await betaRead;
    await expect(first).toHaveCount(0);
    await rotate(alpha);
    await expect(page.getByTestId('conversation-item').getByText(alphaMessage)).toBeVisible();
    lateResponse = page.waitForResponse((response) => (
      response.url().includes('/rest/v1/chat_messages')
      && response.request().headers().authorization === `Bearer ${beta.access_token}`
    ));
  } finally {
    deferBeta = false;
    releaseBetaRead();
  }
  expect((await lateResponse)?.ok()).toBe(true);
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(second).toHaveCount(0);
  const betaCachePrefix = `askmukthiguru_chat_scope_v1:${encodeURIComponent(JSON.stringify([owner, betaTenant]))}:`;
  expect(await page.evaluate((prefix) => Object.keys(localStorage).filter((key) => (
    key.startsWith(prefix) && (localStorage.getItem(key)?.includes('Daily attention') ?? false)
  )), betaCachePrefix)).toEqual([]);
  await rotate(beta);
  await expect(page.getByTestId('conversation-item').getByText(betaMessage)).toBeVisible();
  await expect(first).toHaveCount(0);
  expect(returnedIds.get(`Bearer ${beta.access_token}`)).toEqual([betaId]);
});
