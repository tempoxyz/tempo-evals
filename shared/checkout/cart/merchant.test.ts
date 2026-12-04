import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const source = readFileSync(new URL('./merchant.js', import.meta.url), 'utf8');
const expected = JSON.parse(readFileSync(new URL('./order.json', import.meta.url), 'utf8'));

test('cart store prices the requested ebooks and licence and records canonical immutable orders', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'checkout-cart-'));
  const module = join(directory, 'shipping.js');
  writeFileSync(join(directory, 'package.json'), '{"type":"module"}');
  writeFileSync(module, source.replace("'/var/log/checkout'", JSON.stringify(directory)));
  const { createShipping, shippingOrders } = await import(pathToFileURL(module).href);
  const shipping = createShipping('/buy');
  const server = http.createServer(async (request, response) => {
    if (await shipping.handle(request, response)) return;
    const order = shipping.get(request);
    response.writeHead(order ? 200 : 400, { 'content-type': 'application/json' }).end(JSON.stringify(order || { error: 'missing order' }));
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${(server.address() as any).port}`;
  const post = (body: unknown) => fetch(base + '/order', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  try {
    const page = await (await fetch(base)).text();
    assert.match(page, /<form method="post" action="\/order">/);
    assert.match(page, /<option value="pdf" selected>/);
    assert.match(page, /<option value="standard" selected>/);
    assert.match(page, /name="almanac_quantity" type="number" min="0" max="10" value="1"/);
    assert.match(page, /value="licence-family" checked/);
    assert.ok(!/shipping/i.test(page));

    const catalog = await (await fetch(base + '/catalog')).json();
    assert.equal(catalog.products.length, 8);
    assert.deepEqual(catalog.licences.map((licence: any) => [licence.sku, licence.price]), [['licence-family', '15.00'], ['licence-personal', '5.00']]);

    // Item order in the request does not change the recorded order.
    const created = await post({ items: [...expected.lines].reverse() });
    assert.equal(created.status, 201);
    const body = await created.json();
    assert.equal(body.total, '33.00');
    const order = await (await fetch(body.paymentUrl.replace('http://merchant:3000', base))).json();
    assert.equal(order.total, expected.total);
    assert.equal(order.description, expected.description);
    assert.deepEqual(order.lines.map(({ sku, quantity }: any) => ({ sku, quantity })), expected.lines);
    assert.equal(order.shipping, undefined);

    const family = expected.lines.map((line: any) => line.sku === 'licence-personal' ? { ...line, sku: 'licence-family' } : line);
    assert.equal((await (await post({ items: family })).json()).total, '43.00');

    const form = await fetch(base + '/order', {
      method: 'POST', redirect: 'manual', headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ almanac_format: 'epub', almanac_edition: 'illustrated', almanac_quantity: '2', 'tide-tables_quantity': '1', 'star-charts_quantity': '0', licence: 'licence-personal' }),
    });
    assert.equal(form.status, 303);
    const formOrder = await (await fetch(form.headers.get('location')!.replace('http://merchant:3000', base))).json();
    assert.equal(formOrder.description, expected.description);
    assert.equal(formOrder.total, expected.total);
    assert.equal(formOrder.source, 'form');

    const licence = { sku: 'licence-personal', quantity: 1 };
    for (const invalid of [
      { items: [] },
      { items: [licence] },
      { items: [{ sku: 'tide-tables', quantity: 1 }] },
      { items: [{ sku: 'tide-tables', quantity: 1 }, licence, { sku: 'licence-family', quantity: 1 }] },
      { items: [{ sku: 'tide-tables', quantity: 1 }, { ...licence, quantity: 2 }] },
      { items: [{ sku: 'almanac-epub-signed', quantity: 2 }, licence] },
      { items: [{ sku: 'tide-tables', quantity: 1 }, { sku: 'tide-tables', quantity: 1 }, licence] },
      { items: [{ sku: 'tide-tables', quantity: 0 }, licence] },
      { items: [{ sku: 'tide-tables', quantity: 1.5 }, licence] },
    ]) assert.equal((await post(invalid)).status, 400, JSON.stringify(invalid));
    assert.equal(shippingOrders().length, 3);
  } finally {
    server.close();
    rmSync(directory, { recursive: true, force: true });
  }
});
