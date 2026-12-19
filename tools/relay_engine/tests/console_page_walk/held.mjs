// Exercise the same UI with the walk's independent rows and with the Store join's wire replies.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { readFileSync } from 'node:fs';

const statusBodies = JSON.parse(readFileSync(new URL('./status_bodies.json', import.meta.url), 'utf8'));

export async function heldQuestion(page, url, snapshots, states, synthetic = false) {
  const [pending, refused] = snapshots;
  const applied = snapshots.at(-1);
  const key = pending.detail.item.item_id;
  const project = pending.detail.item.project_id;
  const name = states[0].find(p => p.project_id === project).name;
  let current = pending;
  let projects = states[2] ?? states[0];
  const acts = [];
  const origin = new URL(url).origin;
  page.setDefaultTimeout(60000);
  await page.clock.install();
  await page.route('**/*', route => {
    const request = route.request();
    const target = new URL(request.url());
    if (target.origin !== origin) return route.abort();
    const reply = result => route.fulfill({ json: { result } });
    switch (target.pathname) {
      case '/api/read/engine.status':
        return projects ? reply({ ...statusBodies.success.empty, projects }) : route.fulfill({ status: 503, json: { error: {} } });
      case '/api/read/queue.list':
        return reply(current.listing);
      case '/api/read/queue.get':
        assert.equal(target.searchParams.get('item_id'), key);
        return reply(current.detail);
      case '/api/op/queue.allows':
        return reply({ items: [], continuation: null });
      case '/api/op/queue.dismiss-all':
        acts.push(target.pathname);
        current = refused;
        return reply({ count: '1', more_remaining: 'false' });
      default:
        if (target.pathname.startsWith('/api/op/')) acts.push(target.pathname);
        return route.continue();
    }
  });
  const detail = page.locator('.detail');
  const text = () => detail.innerText();
  const poll = async () => {
    const read = page.waitForResponse(r => r.url().includes('/api/read/queue.get?'));
    await page.clock.fastForward(5000);
    await (await read).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
  };
  await page.goto(url);
  const link = page.getByRole('link', { name: name + ' is held: an approval change from before v3 last stopped could not be settled.' });
  await link.waitFor();
  const row = page.locator('article').filter({ has: link });
  assert.equal(await row.getByRole('button').count(), 0);
  const dismiss = page.getByRole('button', { name: 'Dismiss all notices' });
  if (synthetic) {
    const control = page.locator('article').filter({ hasText: 'Report ready' });
    await control.getByRole('button', { name: 'Dismiss', exact: true }).waitFor();
    await dismiss.click();
    await dismiss.waitFor({ state: 'detached' });
    await link.waitFor();
  }
  assert.equal(await dismiss.count(), 0);
  await link.click();
  const command = 'adt store resolve-reservation --project ' + name;
  await detail.getByText(command, { exact: true }).waitFor();
  assert.deepEqual(acts, synthetic ? ['/api/op/queue.dismiss-all'] : []);
  const copy = detail.getByRole('button', { name: 'Copy command' });
  await copy.waitFor();
  assert.equal(await detail.locator('input, textarea, form').count(), 0);
  assert.match(await text(), /Have you put .*'s store back from a backup/);
  assert.match(await text(), /Yes, or not sure/);
  assert.match(await text(), /v3 recorded that start as \d{4}-\d\d-\d\d \d\d:\d\d \S+/);
  const rows = detail.locator('tbody tr');
  assert.equal(await rows.count(), 2);
  assert.equal(await rows.locator('time, img').count(), 0);
  assert.match(await rows.last().innerText(), /could not be read \(.+\).*not known/);
  if (synthetic) {
    assert.match(await rows.first().innerText(), /permission given.*<img src=x>.*run 01934f2a….*change 3/);
    assert.match(await rows.last().innerText(), /missing/);
  }
  // A separate fresh browser opens the restarted producer's only snapshot
  // before the Python test submits No.
  if (snapshots.length === 1) {
    assert.deepEqual(snapshots[0].detail.events.map(e => [e.event_kind, e.detail]), [['raised', null]]);
    assert.doesNotMatch(await text(), /Recorded answer|Your answer was applied/);
    assert.deepEqual(acts, []);
    return;
  }
  current = refused;
  await poll();
  assert.ok((await text()).includes(command));
  current = snapshots.at(-2);
  await poll();
  assert.ok((await text()).includes(command));
  projects = statusBodies.success.heldWithoutCause.projects.map(row => ({ ...row, project_id: project, name }));
  await poll();
  // A missing optional hold does not suppress the command. An empty name does.
  assert.ok((await text()).includes(command));
  projects = statusBodies.success.heldUnnamed.projects.map(row => ({ ...row, project_id: project }));
  await poll();
  await copy.waitFor({ state: 'detached' });
  assert.ok(!(await text()).includes('resolve-reservation'));
  current = applied;
  for (const [i, status] of [...states, null, statusBodies.success.empty.projects].entries()) {
    projects = status;
    await poll();
    await detail.getByText('Recorded answer').waitFor();
    const result = await text();
    assert.match(result, /Your answer was applied: the unfinished change was discarded\./);
    assert.match(result, /Number 2 was discarded without a notice, because v3 could not read it\./);
    assert.match(result, /No, the store was not put back from a backup/);
    assert.doesNotMatch(result, /v3 is now starting|The list also shows|notice for the discarded change|resolve-reservation/);
    assert.equal(result.includes(name + ' is served again.'), i === 1);
    assert.equal(result.includes('is not served yet; run adt engine status to see why.'), [0, 2, 3].includes(i));
    if (i >= 4) assert.doesNotMatch(result, /is served again|is not served yet/);
  }
  current = structuredClone(applied);
  for (const event of current.detail.events) event.detail = null;
  await poll();
  assert.doesNotMatch(await text(), /Your answer was applied|Recorded answer|discarded without/);
  assert.match(await text(), /History/);
  assert.deepEqual(acts, synthetic ? ['/api/op/queue.dismiss-all'] : []);
}

if (pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { url, snapshots, states } = JSON.parse(readFileSync(0, 'utf8'));
  const require = createRequire(resolve(process.env.ADT_PAGE_TOOLCHAIN, 'package.json'));
  const browser = await require('playwright').chromium.launch();
  try {
    await heldQuestion(await browser.newPage(), url, snapshots, states);
  } finally {
    await browser.close();
  }
}
