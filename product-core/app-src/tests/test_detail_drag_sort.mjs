import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const DETAIL_TEMPLATE = readFileSync(
  resolve(HERE, '../src/product_core_app/web/templates/product_detail.html'),
  'utf8',
);
// Task 11B: the behavior lives in the static product_detail.js file, not in
// the base template. All tests below load that real file.
const DETAIL_SCRIPT = readFileSync(
  resolve(HERE, '../src/product_core_app/web/static/product_detail.js'),
  'utf8',
);
assert.ok(DETAIL_SCRIPT.length > 0, 'product_detail.js must exist and be non-empty');

class FakeClassList {
  constructor() {
    this.values = new Set();
  }

  add(...names) {
    names.forEach(name => this.values.add(name));
  }

  remove(...names) {
    names.forEach(name => this.values.delete(name));
  }

  contains(name) {
    return this.values.has(name);
  }

  toggle(name, force) {
    const next = force === undefined ? !this.values.has(name) : force;
    if (next) this.values.add(name);
    else this.values.delete(name);
    return next;
  }
}

class FakeElement {
  constructor({ tagName = 'div', classes = [], dataset = {}, rect = {}, attributes = {} } = {}) {
    this.tagName = tagName.toLowerCase();
    this.classList = new FakeClassList();
    this.classList.add(...classes);
    this.dataset = { ...dataset };
    this.attributes = new Map(Object.entries(attributes));
    this.rect = { ...rect };
    this.children = [];
    this.parentElement = null;
    this.listeners = new Map();
    this.setPointerCaptureCalls = [];
    this.releasePointerCaptureCalls = [];
    this.pointerCaptureIds = new Set();
    this.insertBeforeCalls = [];
    this.rectReadCount = 0;
    this.textContent = '';
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  async dispatchEvent(event) {
    if (!event.target) event.target = this;
    event.currentTarget = this;
    const listeners = this.listeners.get(event.type) || [];
    for (const listener of listeners) await listener(event);
    return !event.defaultPrevented;
  }

  appendChild(child) {
    if (child.parentElement) {
      const oldIndex = child.parentElement.children.indexOf(child);
      if (oldIndex !== -1) child.parentElement.children.splice(oldIndex, 1);
    }
    child.parentElement = this;
    this.children.push(child);
    return child;
  }

  append(...nodes) {
    nodes.forEach(node => this.appendChild(node));
  }

  insertBefore(child, reference) {
    this.insertBeforeCalls.push({ child, reference });
    if (!reference) throw new Error('insertBefore requires a non-null reference');
    const referenceIndex = this.children.indexOf(reference);
    if (referenceIndex === -1) throw new Error('reference is not a child');
    const oldParent = child.parentElement;
    let oldIndex = -1;
    if (oldParent) {
      oldIndex = oldParent.children.indexOf(child);
      if (oldIndex !== -1) oldParent.children.splice(oldIndex, 1);
    }
    child.parentElement = this;
    const index = oldParent === this && oldIndex !== -1 && oldIndex < referenceIndex
      ? referenceIndex - 1
      : referenceIndex;
    this.children.splice(index, 0, child);
    return child;
  }

  contains(node) {
    let current = node;
    while (current) {
      if (current === this) return true;
      current = current.parentElement;
    }
    return false;
  }

  getBoundingClientRect() {
    this.rectReadCount += 1;
    return this.rect;
  }

  matches(selector) {
    return matchesSelector(this, selector);
  }

  closest(selector) {
    let current = this;
    while (current) {
      if (current.matches(selector)) return current;
      current = current.parentElement;
    }
    return null;
  }

  hasAttribute(name) {
    return this.attributes.has(name);
  }

  setPointerCapture(pointerId) {
    this.setPointerCaptureCalls.push(pointerId);
    this.pointerCaptureIds.add(pointerId);
  }

  releasePointerCapture(pointerId) {
    this.releasePointerCaptureCalls.push(pointerId);
    this.pointerCaptureIds.delete(pointerId);
  }

  hasPointerCapture(pointerId) {
    return this.pointerCaptureIds.has(pointerId);
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  querySelectorAll(selector) {
    const matches = [];
    const visit = node => {
      node.children.forEach(child => {
        if (matchesSelector(child, selector)) matches.push(child);
        visit(child);
      });
    };
    visit(this);
    return matches;
  }
}

class FakeDocument extends FakeElement {
  dispatch(type, event = {}) {
    if (!event.type) event.type = type;
    return this.dispatchEvent(event);
  }
}

class FakeFormData {
  constructor() {
    this.fields = new Map();
  }

  append(name, value) {
    this.fields.set(name, String(value));
  }
}

function matchesSelector(element, selector) {
  return selector.split(',').some(part => {
    const simple = part.trim();
    const tag = simple.match(/^[a-zA-Z][\w-]*/);
    if (tag && element.tagName !== tag[0].toLowerCase()) return false;
    const classNames = [...simple.matchAll(/\.([\w-]+)/g)].map(match => match[1]);
    if (!classNames.every(name => element.classList.contains(name))) return false;
    if (simple.includes('[data-asset-key]') && !('assetKey' in element.dataset)) return false;
    if (simple.includes('[data-detail-add-card]') && !('detailAddCard' in element.dataset)) return false;
    if (simple.includes('[data-product-key]') && !('productKey' in element.dataset)) return false;
    if (simple.includes('[contenteditable]') && !element.attributes.has('contenteditable')) return false;
    if (simple.includes('[contenteditable="true"]')
      && element.attributes.get('contenteditable') !== 'true') return false;
    return true;
  });
}

function makeEvent(type, {
  target = null,
  pointerId = 1,
  pointerType = undefined,
  clientX = 0,
  clientY = 0,
  button = 0,
  ...properties
} = {}) {
  let propagationStopped = false;
  return {
    type,
    target,
    pointerId,
    pointerType,
    clientX,
    clientY,
    button,
    ...properties,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    stopPropagation() {
      propagationStopped = true;
    },
    get propagationStopped() {
      return propagationStopped;
    },
  };
}

function makeDetailItem(assetKey, left, right) {
  const item = new FakeElement({
    classes: ['media-item-wrap'],
    dataset: { assetKey },
    rect: { left, right, top: 0, bottom: 100, width: right - left, height: 100 },
  });
  const handle = new FakeElement({ tagName: 'span', classes: ['drag-handle'] });
  const image = new FakeElement({
    tagName: 'img',
    attributes: { draggable: 'false' },
  });
  const form = new FakeElement({ tagName: 'form' });
  const label = new FakeElement({ tagName: 'label' });
  const input = new FakeElement({ tagName: 'input' });
  const button = new FakeElement({ tagName: 'button' });
  const select = new FakeElement({ tagName: 'select' });
  const textarea = new FakeElement({ tagName: 'textarea' });
  const link = new FakeElement({ tagName: 'a' });
  const editable = new FakeElement({
    attributes: { contenteditable: 'true' },
  });
  const editableEmpty = new FakeElement({
    attributes: { contenteditable: '' },
  });
  const editablePlaintext = new FakeElement({
    attributes: { contenteditable: 'plaintext-only' },
  });

  label.appendChild(input);
  form.append(label, button);
  item.append(handle, image, form, select, textarea, link, editable, editableEmpty, editablePlaintext);
  item.handle = handle;
  item.image = image;
  item.controls = {
    button,
    editable,
    editableEmpty,
    editablePlaintext,
    form,
    input,
    label,
    link,
    select,
    textarea,
  };
  return item;
}

function createHarness({
  errorDetail = 'reorder rejected',
  fetchOk = true,
  fetchPending = false,
  includeAddCard = true,
  pointerSupport = true,
  styleKey = 's1',
  variantKey = 'v1',
} = {}) {
  const page = new FakeElement({
    classes: ['detail-layout'],
    dataset: { productKey: 'p1' },
  });
  const group = new FakeElement();
  const status = new FakeElement({ classes: ['media-status', 'detail-sort-status'] });
  const strip = new FakeElement({
    classes: ['detail-strip', 'detail-sortable'],
    dataset: { styleKey, variantKey },
    rect: { left: 0, right: 560, top: 0, bottom: 120, width: 560, height: 120 },
  });
  const addCard = includeAddCard ? new FakeElement({
    classes: ['detail-add-card'],
    dataset: { detailAddCard: '' },
    rect: { left: 340, right: 550, top: 0, bottom: 120, width: 210, height: 120 },
  }) : null;
  const items = [
    ['a1', 0, 100],
    ['a2', 110, 210],
    ['a3', 220, 320],
  ].map(([assetKey, left, right]) => makeDetailItem(assetKey, left, right));

  page.appendChild(group);
  group.appendChild(status);
  group.appendChild(strip);
  items.forEach(item => strip.appendChild(item));
  if (addCard) strip.appendChild(addCard);

  const document = new FakeDocument();
  document.appendChild(page);
  const fetchCalls = [];
  const selectionCalls = [];
  const reloadCalls = [];
  let releaseFetchGate = null;
  const fetchGate = fetchPending ? new Promise(resolve => {
    releaseFetchGate = resolve;
  }) : null;
  const initialHash = '#style=' + encodeURIComponent(styleKey)
    + '&variant=' + encodeURIComponent(variantKey);
  const windowListeners = new Map();
  const window = {
    __mediaMutationBusy: false,
    location: { hash: initialHash },
    addEventListener(type, listener) {
      const listeners = windowListeners.get(type) || [];
      listeners.push(listener);
      windowListeners.set(type, listeners);
    },
    async dispatchEvent(event) {
      if (!event.target) event.target = window;
      event.currentTarget = window;
      const listeners = windowListeners.get(event.type) || [];
      for (const listener of listeners) await listener(event);
      return !event.defaultPrevented;
    },
  };
  if (pointerSupport) window.PointerEvent = function FakePointerEvent() {};

  const context = {
    document,
    window,
    FormData: FakeFormData,
    fetch: async (url, options) => {
      fetchCalls.push({ url, options });
      if (fetchGate) await fetchGate;
      return {
        ok: fetchOk,
        statusText: fetchOk ? 'OK' : 'Bad Request',
        async json() {
          return fetchOk ? {} : {
            detail: { code: 'media_control_error', message: errorDetail },
          };
        },
      };
    },
    rememberSelection(style, variant) {
      selectionCalls.push({ style, variant });
      window.location.hash = initialHash;
    },
    reloadToSelection(style, variant) {
      reloadCalls.push({ style, variant });
    },
    async readError(response, fallback) {
      try {
        const data = await response.json();
        const detail = data.detail;
        if (detail && typeof detail === 'object') return detail.message || fallback;
        return detail || fallback;
      } catch (_) {
        return fallback;
      }
    },
  };
  if (pointerSupport) context.PointerEvent = window.PointerEvent;
  vm.createContext(context);
  vm.runInContext(DETAIL_SCRIPT, context, { filename: 'product_detail.js' });

  return {
    addCard,
    document,
    fetchCalls,
    initialHash,
    items: new Map(items.map(item => [item.dataset.assetKey, item])),
    reloadCalls,
    releaseFetch: () => {
      if (releaseFetchGate) {
        const release = releaseFetchGate;
        releaseFetchGate = null;
        release();
      }
    },
    selectionCalls,
    status,
    strip,
    window,
  };
}

function order(harness) {
  return harness.strip.children.map(child => child.dataset.assetKey || 'add');
}

function eventTarget(item, target) {
  if (target === 'image') return item.image;
  if (target === 'handle') return item.handle;
  if (target === 'item') return item;
  if (target && item.controls && item.controls[target]) return item.controls[target];
  return target || item;
}

async function dispatchPointer(harness, itemKey, type, {
  target = 'image',
  pointerId = 1,
  pointerType = 'mouse',
  clientX = 0,
  clientY = 0,
  button = 0,
} = {}) {
  const item = harness.items.get(itemKey);
  const event = makeEvent(type, {
    target: eventTarget(item, target),
    pointerId,
    pointerType,
    clientX,
    clientY,
    button,
  });
  if (type === 'pointerdown') await item.dispatchEvent(event);
  else await harness.document.dispatch(type, event);
  return event;
}

async function dispatchMouse(harness, itemKey, type, {
  target = 'image',
  clientX = 0,
  clientY = 0,
  button = 0,
} = {}) {
  const item = harness.items.get(itemKey);
  const event = makeEvent(type, {
    target: eventTarget(item, target),
    clientX,
    clientY,
    button,
  });
  await item.dispatchEvent(event);
  return event;
}

async function dispatchDocument(harness, type, {
  target = null,
  pointerId = 1,
  pointerType = undefined,
  clientX = 0,
  clientY = 0,
  button = 0,
} = {}) {
  return harness.document.dispatch(type, makeEvent(type, {
    target,
    pointerId,
    pointerType,
    clientX,
    clientY,
    button,
  }));
}

async function dispatchWindow(harness, type) {
  return harness.window.dispatchEvent(makeEvent(type, { target: harness.window }));
}

async function completePointerDrag(harness, itemKey, clientX, {
  startX = 10,
  startY = 10,
  pointerId = 1,
  pointerType = 'mouse',
  target = 'image',
} = {}) {
  const item = harness.items.get(itemKey);
  await dispatchPointer(harness, itemKey, 'pointerdown', {
    target, pointerId, pointerType, clientX: startX, clientY: startY,
  });
  await dispatchPointer(harness, itemKey, 'pointermove', {
    target, pointerId, pointerType, clientX: startX + 6, clientY: startY,
  });
  await dispatchPointer(harness, itemKey, 'pointerup', {
    target, pointerId, pointerType, clientX, clientY: startY,
  });
  return item;
}

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
}

function payload(harness) {
  return harness.fetchCalls[0].options.body.fields;
}

test('detail template uses Pointer Events without legacy DnD controls', () => {
  // Task 11B: six-zone tab protocol lives in the main template and the
  // behavior is delegated to the static product_detail.js entry; no inline
  // behavior script remains in the template.
  assert.match(DETAIL_TEMPLATE, /data-product-tabs/);
  assert.match(DETAIL_TEMPLATE, /data-product-tab="detail-media"/);
  assert.match(DETAIL_TEMPLATE, /data-product-panel="detail-media"/);
  assert.match(
    DETAIL_TEMPLATE,
    /defer src="\/static\/product_detail\.js\?v=20260902-task11"/,
  );
  assert.doesNotMatch(DETAIL_TEMPLATE, /initDetailPointerSort|initProductSectionTabs/);
  assert.doesNotMatch(DETAIL_TEMPLATE, /Move detail up|Move detail down|btn-move|moveDetail|▲|▼/);

  // Task 13 will move the drag-sort markup into the _detail_media partial;
  // when it exists, the legacy pointer/DnD contract is asserted against it.
  const detailMediaPartial = resolve(
    HERE,
    '../src/product_core_app/web/templates/product_detail/_detail_media.html',
  );
  if (existsSync(detailMediaPartial)) {
    const detailMarkup = DETAIL_TEMPLATE + readFileSync(detailMediaPartial, 'utf8');
    assert.match(detailMarkup, /<img draggable="false"/);
    assert.doesNotMatch(detailMarkup, /<div[^>]*draggable="true"/);
    assert.match(detailMarkup, /auto-submit-replace/);
    assert.match(detailMarkup, /data-detail-add-card/);
    assert.match(detailMarkup, /Drag detail images to reorder\./);
    assert.ok(detailMarkup.indexOf('data-asset-key=')
      < detailMarkup.indexOf('data-detail-add-card'));
  }

  assert.match(DETAIL_SCRIPT, /function initDetailPointerSort/);
  assert.match(DETAIL_SCRIPT, /pointerdown/);
  assert.match(DETAIL_SCRIPT, /pointermove/);
  assert.match(DETAIL_SCRIPT, /pointerup/);
  assert.match(DETAIL_SCRIPT, /pointercancel/);
  assert.match(DETAIL_SCRIPT, /strip\.setPointerCapture/);
  assert.match(DETAIL_SCRIPT, /releasePointerCapture/);
  assert.match(DETAIL_SCRIPT, /hasPointerCapture/);
  assert.match(DETAIL_SCRIPT, /function pointerInsertIndex/);
  assert.match(DETAIL_SCRIPT, /Order saved/);
  assert.doesNotMatch(DETAIL_SCRIPT, /dragstart|dragover|dragleave|dragend/);
  assert.doesNotMatch(DETAIL_SCRIPT, /detailDropInsertIndex|drop-target|initDetailDragSort/);
  assert.doesNotMatch(DETAIL_SCRIPT, /strip\.addEventListener/);
  assert.match(DETAIL_SCRIPT, /item\.addEventListener\('pointerdown'/);
  assert.match(DETAIL_SCRIPT, /item\.addEventListener\('mousedown'/);
  assert.match(DETAIL_SCRIPT, /document\.addEventListener\('pointermove'/);
  assert.match(DETAIL_SCRIPT, /document\.addEventListener\('pointerup'/);
  assert.match(DETAIL_SCRIPT, /document\.addEventListener\('pointercancel'/);
  assert.match(DETAIL_SCRIPT, /document\.addEventListener\('mousemove'/);
  assert.match(DETAIL_SCRIPT, /document\.addEventListener\('mouseup'/);
  assert.doesNotMatch(DETAIL_SCRIPT, /item\.addEventListener\('pointermove'/);
  assert.doesNotMatch(DETAIL_SCRIPT, /item\.addEventListener\('pointerup'/);
  assert.doesNotMatch(DETAIL_SCRIPT, /item\.addEventListener\('pointercancel'/);
  assert.doesNotMatch(DETAIL_SCRIPT, /event\.pointerType === 'mouse'/);
  assert.doesNotMatch(DETAIL_SCRIPT, /lastPointerDownAt|Date\.now\(\)/);
  // persistDetailOrder must never reload the page; only remember the
  // selection so the in-place save keeps the current view.
  const persistStart = DETAIL_SCRIPT.indexOf('function persistDetailOrder');
  const pointerStart = DETAIL_SCRIPT.indexOf('function pointerInsertIndex', persistStart);
  assert.ok(persistStart !== -1 && pointerStart !== -1);
  assert.doesNotMatch(
    DETAIL_SCRIPT.slice(persistStart, pointerStart),
    /reloadToSelection/,
  );
});

test('mouse, touch, and pen pointerdown from image or handle captures and prevents default', async () => {
  for (const pointerType of ['mouse', 'touch', 'pen']) {
    for (const target of ['image', 'handle']) {
    const harness = createHarness();
    const item = harness.items.get('a2');

    const down = await dispatchPointer(harness, 'a2', 'pointerdown', {
      target, pointerId: 7, pointerType, clientX: 120, clientY: 20,
    });

    assert.equal(down.defaultPrevented, true);
    assert.deepEqual(harness.strip.setPointerCaptureCalls, [7]);
    assert.deepEqual(item.setPointerCaptureCalls, []);
    await dispatchPointer(harness, 'a2', 'pointerup', {
      target, pointerId: 7, pointerType, clientX: 120, clientY: 20,
    });
    assert.deepEqual(harness.strip.releasePointerCaptureCalls, [7]);
    assert.equal(harness.strip.hasPointerCapture(7), false);
    }
  }
});

test('controls, non-card targets, and non-primary buttons do not start sorting', async () => {
  const harness = createHarness();
  const item = harness.items.get('a1');
  const controls = ['item', 'input', 'button', 'select', 'textarea', 'label', 'form', 'link', 'editable'];

  for (const target of controls) {
    await dispatchPointer(harness, 'a1', 'pointerdown', {
      target, pointerId: controls.indexOf(target) + 1, clientX: 20, clientY: 20,
    });
  }
  await dispatchPointer(harness, 'a1', 'pointerdown', {
    target: 'image', pointerId: 99, clientX: 20, clientY: 20, button: 2,
  });

  assert.deepEqual(item.setPointerCaptureCalls, []);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, []);
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
});

test('movement below five pixels neither reorders nor fetches', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', {
    clientX: 110, clientY: 20,
  });
  const move = makeEvent('pointermove', {
    target: item.image, pointerId: 1, clientX: 114, clientY: 20,
  });
  await harness.document.dispatch('pointermove', move);
  assert.equal(move.defaultPrevented, false);
  assert.equal(item.classList.contains('pointer-dragging'), false);
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);

  await dispatchPointer(harness, 'a2', 'pointerup', {
    clientX: 114, clientY: 20,
  });
  assert.equal(harness.fetchCalls.length, 0);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
});

test('movement at or above threshold activates and pointerup saves final position', async () => {
  const harness = createHarness();
  const item = harness.items.get('a1');

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    clientX: 10, clientY: 20,
  });
  const move = makeEvent('pointermove', {
    target: item.image, pointerId: 1, clientX: 16, clientY: 20,
  });
  await harness.document.dispatch('pointermove', move);
  assert.equal(move.defaultPrevented, true);
  assert.equal(item.classList.contains('pointer-dragging'), true);

  await dispatchPointer(harness, 'a1', 'pointerup', {
    clientX: 260, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(payload(harness).get('asset_keys'), 'a2,a1,a3');
});

test('pointermove updates DOM and pointerup recomputes from current release point', async () => {
  const harness = createHarness();
  const item = harness.items.get('a3');
  const firstRectReads = harness.items.get('a1').rectReadCount;

  await dispatchPointer(harness, 'a3', 'pointerdown', {
    clientX: 250, clientY: 20,
  });
  await dispatchPointer(harness, 'a3', 'pointermove', {
    clientX: 20, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a3', 'a1', 'a2', 'add']);
  assert.ok(harness.items.get('a1').rectReadCount > firstRectReads);

  await dispatchPointer(harness, 'a3', 'pointerup', {
    clientX: 108, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a1', 'a3', 'a2', 'add']);
  assert.equal(payload(harness).get('asset_keys'), 'a1,a3,a2');
});

test('pointerup outside the card completes through document tracking', async () => {
  const harness = createHarness();
  const item = harness.items.get('a1');
  const outside = new FakeElement({ tagName: 'div' });

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    clientX: 10, clientY: 20,
  });
  await dispatchPointer(harness, 'a1', 'pointermove', {
    clientX: 16, clientY: 20,
  });
  await harness.document.dispatch('pointerup', makeEvent('pointerup', {
    target: outside, pointerId: 1, clientX: 330, clientY: 20,
  }));

  assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
});

test('first, last, gap, and Add Detail placement preserve the anchor', async () => {
  const cases = [
    ['a3', -20, ['a3', 'a1', 'a2', 'add']],
    ['a1', 330, ['a2', 'a3', 'a1', 'add']],
    ['a3', 108, ['a1', 'a3', 'a2', 'add']],
    ['a2', 420, ['a1', 'a3', 'a2', 'add']],
  ];

  for (const [itemKey, clientX, expected] of cases) {
    const harness = createHarness();
    await completePointerDrag(harness, itemKey, clientX, {
      startX: itemKey === 'a3' ? 250 : 10,
    });
    assert.deepEqual(order(harness), expected);
    assert.equal(order(harness).at(-1), 'add');
  }
});

test('same final order performs zero requests', async () => {
  const harness = createHarness();

  await completePointerDrag(harness, 'a1', 20);

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(harness.window.__mediaMutationBusy, false);
});

test('successful save is in-place, clears state, reports saved, and preserves hash', async () => {
  const harness = createHarness({
    styleKey: 'style with / special',
    variantKey: 'variant & special',
  });

  await completePointerDrag(harness, 'a1', 330);

  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.reloadCalls.length, 0);
  assert.equal(harness.window.__mediaMutationBusy, false);
  assert.equal(harness.strip.classList.contains('submitting'), false);
  assert.equal(harness.status.textContent, 'Order saved');
  assert.equal(harness.status.dataset.state, 'saved');
  assert.deepEqual(harness.selectionCalls, [{
    style: 'style with / special',
    variant: 'variant & special',
  }]);
  assert.equal(harness.window.location.hash, harness.initialHash);
});

test('deferred save blocks a second gesture and ignores duplicate pointerup', async () => {
  const harness = createHarness({ fetchPending: true });
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  const savePromise = harness.document.dispatch('pointerup', makeEvent('pointerup', {
    target: item.image, pointerId: 1, clientX: 20, clientY: 20,
  }));
  await flushMicrotasks();
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.window.__mediaMutationBusy, true);
  assert.equal(harness.strip.classList.contains('submitting'), true);
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    pointerId: 2, clientX: 20, clientY: 20,
  });
  assert.deepEqual(harness.items.get('a1').setPointerCaptureCalls, []);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
  await harness.document.dispatch('pointerup', makeEvent('pointerup', {
    target: item.image, pointerId: 1, clientX: 330, clientY: 20,
  }));
  assert.equal(harness.fetchCalls.length, 1);
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);

  harness.releaseFetch();
  await savePromise;
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.window.__mediaMutationBusy, false);
  assert.equal(harness.status.dataset.state, 'saved');
});

test('failed save restores original order and clears busy state', async () => {
  const harness = createHarness({ fetchOk: false });

  await completePointerDrag(harness, 'a2', 20);

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.window.__mediaMutationBusy, false);
  assert.equal(harness.strip.classList.contains('submitting'), false);
  assert.equal(
    harness.status.textContent,
    'Save failed. Order restored. reorder rejected',
  );
  assert.equal(harness.status.dataset.state, 'error');
});

test('failed save shows a safe service message without paths or traceback', async () => {
  const harness = createHarness({
    fetchOk: false,
    errorDetail: 'Rejected at /tmp/private/product.json\nTraceback: private stack',
  });

  await completePointerDrag(harness, 'a2', 20);

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(
    harness.status.textContent,
    'Save failed. Order restored. Rejected at [path]',
  );
  assert.doesNotMatch(harness.status.textContent, /\/tmp|Traceback|private stack/);
  assert.equal(harness.status.dataset.state, 'error');
});

test('pointercancel restores an active unsaved reorder', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);
  await harness.document.dispatch('pointercancel', makeEvent('pointercancel', {
    target: item, pointerId: 1,
  }));

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
});

test('window blur before submission restores the original order', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  await dispatchWindow(harness, 'blur');

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(harness.window.__mediaMutationBusy, false);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
});

test('missing Add Detail restores without null insertion or a request', async () => {
  const harness = createHarness({ includeAddCard: false });
  const item = harness.items.get('a1');

  await dispatchPointer(harness, 'a1', 'pointerdown', { clientX: 10, clientY: 20 });
  await dispatchPointer(harness, 'a1', 'pointermove', { clientX: 16, clientY: 20 });
  await harness.document.dispatch('pointerup', makeEvent('pointerup', {
    target: item.image, pointerId: 1, clientX: 330, clientY: 20,
  }));

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3']);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(harness.strip.insertBeforeCalls.length, 0);
});

test('busy appearing before pointerup restores original order without saving', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);
  harness.window.__mediaMutationBusy = true;

  await harness.document.dispatch('pointerup', makeEvent('pointerup', {
    target: item.image, pointerId: 1, clientX: 20, clientY: 20,
  }));

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
  assert.equal(item.classList.contains('pointer-dragging'), false);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
});

test('busy appearing during active movement restores and resets the gesture', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  harness.window.__mediaMutationBusy = true;
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 330, clientY: 20 });

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(item.classList.contains('pointer-dragging'), false);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
  harness.window.__mediaMutationBusy = false;
  await dispatchPointer(harness, 'a2', 'pointerup', { clientX: 330, clientY: 20 });
  assert.equal(harness.fetchCalls.length, 0);
});

test('cancel with a different pointer id does not cancel the active gesture', async () => {
  const harness = createHarness();
  const item = harness.items.get('a2');

  await dispatchPointer(harness, 'a2', 'pointerdown', { clientX: 120, clientY: 20 });
  await dispatchPointer(harness, 'a2', 'pointermove', { clientX: 20, clientY: 20 });
  await harness.document.dispatch('pointercancel', makeEvent('pointercancel', {
    target: item, pointerId: 99,
  }));
  assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);
  assert.equal(item.classList.contains('pointer-dragging'), true);

  await harness.document.dispatch('pointercancel', makeEvent('pointercancel', {
    target: item, pointerId: 1,
  }));
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
});

test('touch and pen pointer gestures sort normally', async () => {
  for (const pointerType of ['touch', 'pen']) {
    const harness = createHarness();
    const item = harness.items.get('a2');

    await dispatchPointer(harness, 'a2', 'pointerdown', {
      pointerType, clientX: 120, clientY: 20,
    });
    await dispatchDocument(harness, 'pointermove', {
      pointerType, pointerId: 1, clientX: 20, clientY: 20,
    });
    await dispatchDocument(harness, 'pointerup', {
      pointerType, pointerId: 1, clientX: 20, clientY: 20,
    });

    assert.deepEqual(order(harness), ['a2', 'a1', 'a3', 'add']);
    assert.equal(harness.fetchCalls.length, 1);
    assert.deepEqual(harness.strip.setPointerCaptureCalls, [1]);
    assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1]);
  }
});

test('any contenteditable value is excluded as an interaction target', async () => {
  const harness = createHarness();
  const item = harness.items.get('a1');

  for (const target of ['editableEmpty', 'editable', 'editablePlaintext']) {
    await dispatchPointer(harness, 'a1', 'pointerdown', {
      target, pointerId: target.length, clientX: 20, clientY: 20,
    });
  }

  assert.deepEqual(item.setPointerCaptureCalls, []);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, []);
  assert.equal(harness.fetchCalls.length, 0);
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
});

test('exactly five pixels activates while 4.99 pixels does not', async () => {
  const below = createHarness();
  const belowItem = below.items.get('a2');
  await dispatchPointer(below, 'a2', 'pointerdown', { clientX: 100, clientY: 20 });
  const belowMove = makeEvent('pointermove', {
    target: belowItem.image, pointerId: 1, clientX: 104.99, clientY: 20,
  });
  await below.document.dispatch('pointermove', belowMove);
  assert.equal(belowMove.defaultPrevented, false);
  assert.equal(belowItem.classList.contains('pointer-dragging'), false);
  await dispatchPointer(below, 'a2', 'pointerup', { clientX: 104.99, clientY: 20 });

  const exact = createHarness();
  const exactItem = exact.items.get('a2');
  await dispatchPointer(exact, 'a2', 'pointerdown', { clientX: 100, clientY: 20 });
  const exactMove = makeEvent('pointermove', {
    target: exactItem.image, pointerId: 1, clientX: 105, clientY: 20,
  });
  await exact.document.dispatch('pointermove', exactMove);
  assert.equal(exactMove.defaultPrevented, true);
  assert.equal(exactItem.classList.contains('pointer-dragging'), true);
  await dispatchPointer(exact, 'a2', 'pointerup', { clientX: 105, clientY: 20 });

  assert.equal(below.fetchCalls.length, 0);
  assert.equal(exact.fetchCalls.length, 0);
});

test('busy state blocks a new pointerdown gesture', async () => {
  const harness = createHarness();
  const item = harness.items.get('a1');
  harness.window.__mediaMutationBusy = true;

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    pointerId: 2, clientX: 20, clientY: 20,
  });

  assert.deepEqual(item.setPointerCaptureCalls, []);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, []);
  assert.equal(harness.fetchCalls.length, 0);
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
});

test('desktop mouse Pointer stream sorts from image and handle without Mouse Events', async () => {
  for (const target of ['image', 'handle']) {
    const harness = createHarness({ pointerSupport: true });
    const item = harness.items.get('a1');

    assert.equal(item.listeners.get('pointerdown')?.length, 1);
    assert.equal(item.listeners.has('mousedown'), false);
    assert.equal(harness.document.listeners.get('pointermove')?.length, 1);
    assert.equal(harness.document.listeners.get('pointerup')?.length, 1);
    assert.equal(harness.document.listeners.get('pointercancel')?.length, 1);
    assert.equal(harness.document.listeners.has('mousemove'), false);
    assert.equal(harness.document.listeners.has('mouseup'), false);

    await completePointerDrag(harness, 'a1', 330, {
      target,
      pointerId: 41,
      pointerType: 'mouse',
    });

    assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);
    assert.equal(harness.fetchCalls.length, 1);
    assert.deepEqual(harness.strip.setPointerCaptureCalls, [41]);
    assert.deepEqual(harness.strip.releasePointerCaptureCalls, [41]);
    assert.deepEqual(item.setPointerCaptureCalls, []);
  }
});

test('Pointer support disables compatibility Mouse listeners and saves exactly once', async () => {
  const harness = createHarness({ pointerSupport: true });

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    pointerType: 'mouse', pointerId: 1, clientX: 10, clientY: 20,
  });
  await dispatchMouse(harness, 'a1', 'mousedown', {
    clientX: 10, clientY: 20,
  });
  await dispatchDocument(harness, 'mousemove', {
    clientX: 330, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  await dispatchDocument(harness, 'pointermove', {
    pointerType: 'mouse', pointerId: 1, clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'pointerup', {
    pointerType: 'mouse', pointerId: 1, clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'mouseup', {
    clientX: 330, clientY: 20,
  });

  assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.reloadCalls.length, 0);
});

test('Mouse fallback sorts from image or handle when Pointer Events are unavailable', async () => {
  for (const target of ['image', 'handle']) {
    const harness = createHarness({ pointerSupport: false });
    const item = harness.items.get('a1');
    assert.equal(harness.window.PointerEvent, undefined);
    assert.equal(item.listeners.has('pointerdown'), false);
    assert.equal(item.listeners.get('mousedown')?.length, 1);
    assert.equal(harness.document.listeners.has('pointermove'), false);
    assert.equal(harness.document.listeners.has('pointerup'), false);
    assert.equal(harness.document.listeners.get('mousemove')?.length, 1);
    assert.equal(harness.document.listeners.get('mouseup')?.length, 1);

    const down = await dispatchMouse(harness, 'a1', 'mousedown', {
      target, clientX: 10, clientY: 20,
    });
    assert.equal(down.defaultPrevented, true);
    await dispatchDocument(harness, 'mousemove', {
      clientX: 330, clientY: 20,
    });
    await dispatchDocument(harness, 'mouseup', {
      clientX: 330, clientY: 20,
    });

    assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);
    assert.equal(harness.fetchCalls.length, 1);
    assert.deepEqual(harness.strip.setPointerCaptureCalls, []);
  }
});

test('Mouse Events do not start a gesture when Pointer Events are supported', async () => {
  const harness = createHarness({ pointerSupport: true });

  assert.notEqual(harness.window.PointerEvent, undefined);
  await dispatchMouse(harness, 'a1', 'mousedown', {
    target: 'image', clientX: 10, clientY: 20,
  });
  await dispatchDocument(harness, 'mousemove', {
    clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'mouseup', {
    clientX: 330, clientY: 20,
  });

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
});

test('a new Pointer gesture starts after capture is released by a completed gesture', async () => {
  const harness = createHarness();

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    clientX: 10, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    pointerId: 1, clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'pointerup', {
    pointerId: 1, clientX: 330, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    pointerId: 2, clientX: 310, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    pointerId: 2, clientX: 20, clientY: 20,
  });
  await dispatchDocument(harness, 'pointerup', {
    pointerId: 2, clientX: 20, clientY: 20,
  });

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 2);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1, 2]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1, 2]);
});

test('a new Pointer gesture starts after pointercancel releases capture', async () => {
  const harness = createHarness();

  await dispatchPointer(harness, 'a2', 'pointerdown', {
    clientX: 120, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    pointerId: 1, clientX: 20, clientY: 20,
  });
  await dispatchDocument(harness, 'pointercancel', {
    pointerId: 1, clientX: 20, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);

  await dispatchPointer(harness, 'a2', 'pointerdown', {
    pointerId: 2, clientX: 120, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    pointerId: 2, clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'pointerup', {
    pointerId: 2, clientX: 330, clientY: 20,
  });

  assert.deepEqual(order(harness), ['a1', 'a3', 'a2', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
  assert.deepEqual(harness.strip.setPointerCaptureCalls, [1, 2]);
  assert.deepEqual(harness.strip.releasePointerCaptureCalls, [1, 2]);
});

test('document pointerup outside the card completes the reorder', async () => {
  const harness = createHarness();
  const outside = new FakeElement({ tagName: 'div' });

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    clientX: 10, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    target: outside, pointerId: 1, clientX: 330, clientY: 20,
  });
  await dispatchDocument(harness, 'pointerup', {
    target: outside, pointerId: 1, clientX: 330, clientY: 20,
  });

  assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);
  assert.equal(harness.fetchCalls.length, 1);
});

test('window blur restores an unsubmitted document pointer gesture', async () => {
  const harness = createHarness();

  await dispatchPointer(harness, 'a1', 'pointerdown', {
    clientX: 10, clientY: 20,
  });
  await dispatchDocument(harness, 'pointermove', {
    pointerId: 1, clientX: 330, clientY: 20,
  });
  assert.deepEqual(order(harness), ['a2', 'a3', 'a1', 'add']);

  await dispatchWindow(harness, 'blur');

  assert.deepEqual(order(harness), ['a1', 'a2', 'a3', 'add']);
  assert.equal(harness.fetchCalls.length, 0);
});
