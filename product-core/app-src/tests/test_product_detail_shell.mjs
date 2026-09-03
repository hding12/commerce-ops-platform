// Shell tests for product_detail.js — the real static interaction layer.
// Covers six-zone tabs + URL hash, gallery filters, dialogs + focus restore,
// repeated-initialization idempotency, unified confirmations, and migrated
// behaviors (folded, style/variant switching, media XHR forms).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = readFileSync(
  resolve(HERE, '../src/product_core_app/web/static/product_detail.js'),
  'utf8',
);
assert.ok(SCRIPT.length > 0, 'product_detail.js must exist and be non-empty');

const SIX_PANELS = [
  'product-data',
  'inventory',
  'hero-versions',
  'detail-media',
  'attributes',
  'diagnostics',
];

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

function matchesCompound(element, compound) {
  const idMatch = compound.match(/^#([\w-]+)/);
  if (idMatch && element.id !== idMatch[1]) return false;
  const tag = compound.match(/^[a-zA-Z][\w-]*/);
  if (tag && element.tagName !== tag[0].toLowerCase()) return false;
  const classNames = [...compound.matchAll(/\.([\w-]+)/g)].map(match => match[1]);
  if (!classNames.every(name => element.classList.contains(name))) return false;
  const attrs = [...compound.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)]
    .map(match => ({ name: match[1], value: match[2] }));
  for (const attr of attrs) {
    let actual;
    if (attr.name.startsWith('data-')) {
      const rest = attr.name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      actual = element.dataset[rest] !== undefined
        ? element.dataset[rest]
        : element.attributes.get(attr.name);
    } else {
      actual = element.attributes.get(attr.name);
    }
    if (attr.value !== undefined) {
      if (String(actual) !== attr.value) return false;
    } else if (actual === undefined || actual === null) {
      return false;
    }
  }
  return true;
}

function matchesSelector(element, selector) {
  return selector.split(',').some(part => {
    const compounds = part.trim().split(/\s+/).filter(Boolean);
    if (!compounds.length) return false;
    let node = element;
    if (!matchesCompound(node, compounds[compounds.length - 1])) return false;
    for (let index = compounds.length - 2; index >= 0; index -= 1) {
      node = node.parentElement;
      let found = false;
      while (node) {
        if (matchesCompound(node, compounds[index])) {
          found = true;
          break;
        }
        node = node.parentElement;
      }
      if (!found) return false;
    }
    return true;
  });
}

class FakeElement {
  constructor({
    tagName = 'div',
    classes = [],
    dataset = {},
    attributes = {},
    id = '',
    value = undefined,
  } = {}) {
    this.tagName = tagName.toLowerCase();
    this.classList = new FakeClassList();
    this.classList.add(...classes);
    this.dataset = { ...dataset };
    this.attributes = new Map(Object.entries(attributes));
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.ownerDocument = null;
    this.listeners = new Map();
    this.style = {};
    this.hidden = false;
    this.textContent = '';
    this.disabled = false;
    this.tabIndex = 0;
    this.focused = false;
    this.value = value;
    this.files = null;
    this.form = null;
    this.action = attributes.action || '';
  }

  addEventListener(type, listener, capture) {
    const entries = this.listeners.get(type) || [];
    entries.push({ listener, capture: Boolean(capture) });
    this.listeners.set(type, entries);
  }

  async dispatchEvent(event) {
    if (!event.target) event.target = this;
    event.currentTarget = this;
    const path = [];
    let node = this;
    while (node) {
      path.unshift(node);
      node = node.parentElement;
    }
    const run = async (element, phase) => {
      const entries = element.listeners.get(event.type) || [];
      for (const entry of entries) {
        if (event._stoppedImmediate) break;
        if (phase === 'capture' && !entry.capture) continue;
        if (phase === 'bubble' && entry.capture) continue;
        event.currentTarget = element;
        await entry.listener(event);
      }
    };
    for (let index = 0; index < path.length - 1; index += 1) {
      await run(path[index], 'capture');
      if (event._stoppedImmediate) break;
    }
    if (!event._stoppedImmediate) await run(this, 'target');
    if (!event._stoppedImmediate) {
      for (let index = path.length - 2; index >= 0; index -= 1) {
        await run(path[index], 'bubble');
        if (event._stoppedImmediate) break;
      }
    }
    return !event.defaultPrevented;
  }

  appendChild(child) {
    if (child.parentElement) {
      const oldIndex = child.parentElement.children.indexOf(child);
      if (oldIndex !== -1) child.parentElement.children.splice(oldIndex, 1);
    }
    child.parentElement = this;
    if (this.ownerDocument) child.ownerDocument = this.ownerDocument;
    this.children.push(child);
    return child;
  }

  append(...nodes) {
    nodes.forEach(node => this.appendChild(node));
  }

  insertBefore(child, reference) {
    const referenceIndex = this.children.indexOf(reference);
    if (referenceIndex === -1) throw new Error('reference is not a child');
    const oldParent = child.parentElement;
    let oldIndex = -1;
    if (oldParent) {
      oldIndex = oldParent.children.indexOf(child);
      if (oldIndex !== -1) oldParent.children.splice(oldIndex, 1);
    }
    child.parentElement = this;
    if (this.ownerDocument) child.ownerDocument = this.ownerDocument;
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
    return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 };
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

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name === 'id') this.id = String(value);
  }

  getAttribute(name) {
    if (this.attributes.has(name)) return this.attributes.get(name);
    if (name.startsWith('data-')) {
      const rest = name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (this.dataset[rest] !== undefined) return this.dataset[rest];
    }
    return null;
  }

  focus() {
    this.focused = true;
    if (this.ownerDocument) this.ownerDocument.activeElement = this;
  }

  click() {
    return this.dispatchEvent(makeEvent('click', { target: this }));
  }

  requestSubmit() {
    return this.dispatchEvent(makeEvent('submit', { target: this }));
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
  constructor() {
    super({ tagName: '#document' });
    this.readyState = 'complete';
    this.activeElement = null;
    this.isDocument = true;
  }

  appendChild(child) {
    child.ownerDocument = this;
    super.appendChild(child);
    const walk = node => node.children.forEach(candidate => {
      candidate.ownerDocument = this;
      walk(candidate);
    });
    walk(child);
    return child;
  }

  dispatch(type, event = {}) {
    if (!event.type) event.type = type;
    return this.dispatchEvent(event);
  }

  createElement(tagName) {
    return new FakeElement({ tagName });
  }
}

class FakeFormData {
  constructor(form) {
    this.fields = new Map();
    if (form && typeof form.querySelectorAll === 'function') {
      form.querySelectorAll('input,select,textarea').forEach(control => {
        const name = control.getAttribute('name');
        if (name) this.fields.set(name, control.value === undefined ? '' : control.value);
      });
    }
  }

  append(name, value) {
    this.fields.set(name, String(value));
  }

  get(name) {
    return this.fields.has(name) ? this.fields.get(name) : null;
  }
}

function makeEvent(type, {
  target = null,
  key = '',
  button = 0,
  ...properties
} = {}) {
  return {
    type,
    target,
    key,
    button,
    ...properties,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    stopPropagation() {
      this._stopped = true;
    },
    stopImmediatePropagation() {
      this._stoppedImmediate = true;
      this._stopped = true;
    },
  };
}

function makeStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
  };
}

function runScript(context) {
  vm.createContext(context);
  vm.runInContext(SCRIPT, context, { filename: 'product_detail.js' });
  return context;
}

function createHarness({
  document = new FakeDocument(),
  hash = '',
  confirmResult = true,
  fetchOk = true,
  pointerSupport = false,
} = {}) {
  const fetchCalls = [];
  const reloadCalls = [];
  const historyCalls = [];
  const confirmCalls = [];
  const window = {
    location: {
      hash,
      pathname: '/products/p1',
      reload() {
        reloadCalls.push(true);
      },
    },
    history: {
      replaceState(_state, _title, url) {
        historyCalls.push(url);
        window.location.hash = url;
      },
    },
    sessionStorage: makeStorage(),
    setTimeout(callback) {
      callback();
      return 0;
    },
    confirm(message) {
      confirmCalls.push(message);
      return confirmResult;
    },
    __mediaMutationBusy: false,
    addEventListener() {},
    dispatchEvent() {
      return true;
    },
  };
  if (pointerSupport) window.PointerEvent = function FakePointerEvent() {};

  const context = {
    document,
    window,
    FormData: FakeFormData,
    fetch: async (url, options) => {
      fetchCalls.push({ url, options });
      if (!fetchOk) {
        return {
          ok: false,
          statusText: 'Bad Request',
          async json() {
            return { detail: { code: 'media_control_error', message: 'rejected' } };
          },
        };
      }
      return { ok: true, statusText: 'OK', async json() { return {}; } };
    },
  };
  return {
    confirmCalls,
    context,
    document,
    fetchCalls,
    historyCalls,
    reloadCalls,
    window,
  };
}

function start(harness) {
  vm.createContext(harness.context);
  vm.runInContext(SCRIPT, harness.context, { filename: 'product_detail.js' });
  return harness;
}

function makeTabHarness(options) {
  const harness = createHarness(options);
  const tablist = new FakeElement({
    tagName: 'nav',
    classes: ['product-section-tabs'],
    dataset: { productTabs: '' },
  });
  const tabs = SIX_PANELS.map(name => new FakeElement({
    tagName: 'button',
    dataset: { productTab: name },
    attributes: { role: 'tab' },
    id: 'tab-' + name,
  }));
  tabs.forEach(tab => tablist.appendChild(tab));
  const panels = SIX_PANELS.map(name => new FakeElement({
    dataset: { productPanel: name },
    attributes: { role: 'tabpanel' },
    id: 'panel-' + name,
  }));
  harness.document.appendChild(tablist);
  panels.forEach(panel => harness.document.appendChild(panel));
  harness.tablist = tablist;
  harness.tabs = new Map(SIX_PANELS.map((name, index) => [name, tabs[index]]));
  harness.panels = new Map(SIX_PANELS.map((name, index) => [name, panels[index]]));
  return start(harness);
}

function hashParams(hash) {
  const params = {};
  String(hash || '').replace(/^#/, '').split('&').forEach(pair => {
    if (!pair) return;
    const index = pair.indexOf('=');
    const key = index === -1 ? pair : pair.slice(0, index);
    const value = index === -1 ? '' : pair.slice(index + 1);
    params[decodeURIComponent(key)] = decodeURIComponent(value);
  });
  return params;
}

function selectedTabNames(harness) {
  const names = [];
  harness.tabs.forEach((tab, name) => {
    if (tab.attributes.get('aria-selected') === 'true') names.push(name);
  });
  return names;
}

function visiblePanels(harness) {
  const names = [];
  harness.panels.forEach((panel, name) => {
    if (!panel.hidden) names.push(name);
  });
  return names;
}

// ── Six-zone tabs ────────────────────────────────────────────────────────

test('tabs default to product-data and switch on click with hash update', async () => {
  const harness = makeTabHarness({ hash: '#style=s1&variant=v1&utm=keep' });

  assert.deepEqual(visiblePanels(harness), ['product-data']);
  assert.deepEqual(selectedTabNames(harness), ['product-data']);
  assert.equal(harness.tabs.get('product-data').tabIndex, 0);
  assert.equal(harness.tabs.get('inventory').tabIndex, -1);

  await harness.tabs.get('inventory').click();

  assert.deepEqual(visiblePanels(harness), ['inventory']);
  assert.deepEqual(selectedTabNames(harness), ['inventory']);
  assert.equal(harness.tabs.get('inventory').focused, true);
  const params = hashParams(harness.window.location.hash);
  assert.equal(params.section, 'inventory');
  assert.equal(params.style, 's1');
  assert.equal(params.variant, 'v1');
  assert.equal(params.utm, 'keep');
});

test('hash section restores selection on load and keeps style/variant', () => {
  const harness = makeTabHarness({
    hash: '#section=diagnostics&style=s1&variant=v1&unknown=keep',
  });

  assert.deepEqual(visiblePanels(harness), ['diagnostics']);
  assert.deepEqual(selectedTabNames(harness), ['diagnostics']);
  const params = hashParams(harness.window.location.hash);
  assert.equal(params.style, 's1');
  assert.equal(params.variant, 'v1');
  assert.equal(params.unknown, 'keep');
});

test('invalid hash section falls back to product-data', () => {
  const harness = makeTabHarness({ hash: '#section=does-not-exist' });

  assert.deepEqual(visiblePanels(harness), ['product-data']);
  assert.deepEqual(selectedTabNames(harness), ['product-data']);
});

test('tab keyboard Left/Right/Home/End move focus and selection', async () => {
  const harness = makeTabHarness();
  const tabs = SIX_PANELS.map(name => harness.tabs.get(name));

  await harness.tabs.get('product-data').dispatchEvent(
    makeEvent('keydown', { key: 'ArrowRight', target: tabs[0] }),
  );
  assert.deepEqual(visiblePanels(harness), ['inventory']);
  assert.equal(harness.tabs.get('inventory').focused, true);

  await harness.tabs.get('inventory').dispatchEvent(
    makeEvent('keydown', { key: 'End', target: tabs[1] }),
  );
  assert.deepEqual(visiblePanels(harness), ['diagnostics']);
  assert.equal(harness.tabs.get('diagnostics').focused, true);

  await harness.tabs.get('diagnostics').dispatchEvent(
    makeEvent('keydown', { key: 'Home', target: tabs[5] }),
  );
  assert.deepEqual(visiblePanels(harness), ['product-data']);

  await harness.tabs.get('product-data').dispatchEvent(
    makeEvent('keydown', { key: 'ArrowLeft', target: tabs[0] }),
  );
  assert.deepEqual(visiblePanels(harness), ['diagnostics']);
});

test('missing section DOM never throws on init', () => {
  const document = new FakeDocument();
  const harness = start(createHarness({ document }));
  assert.ok(harness.context);
  assert.equal(harness.window.__mediaMutationBusy, false);
});

// ── Repeated initialization ─────────────────────────────────────────────

test('repeated init does not re-bind listeners', async () => {
  const harness = makeTabHarness();
  const clickCountBefore = harness.document.listeners.get('click').length;
  const submitCountBefore = harness.document.listeners.get('submit')
    ? harness.document.listeners.get('submit').length
    : 0;

  vm.runInContext(SCRIPT, harness.context, { filename: 'product_detail.js:again' });

  assert.equal(harness.document.listeners.get('click').length, clickCountBefore);
  const submitAfter = harness.document.listeners.get('submit') || [];
  assert.equal(submitAfter.length, submitCountBefore);

  await harness.tabs.get('attributes').click();
  assert.deepEqual(visiblePanels(harness), ['attributes']);
});

// ── Gallery filters ─────────────────────────────────────────────────────

function buildGallery({ cards = [
  ['c1', 'hero', 's1', 'v1'],
  ['c2', 'detail', 's1', 'v1'],
  ['c3', 'hero', 's2', 'v2'],
] } = {}) {
  const gallery = new FakeElement({ dataset: { gallery: '' } });
  const roleFilter = new FakeElement({
    tagName: 'select',
    dataset: { galleryFilter: 'role' },
    value: '',
  });
  const styleFilter = new FakeElement({
    tagName: 'select',
    dataset: { galleryFilter: 'style' },
    value: '',
  });
  const variantFilter = new FakeElement({
    tagName: 'select',
    dataset: { galleryFilter: 'variant' },
    value: '',
  });
  const empty = new FakeElement({ dataset: { galleryEmpty: '' } });
  empty.hidden = true;
  const cardNodes = cards.map(([key, role, style, variant]) => new FakeElement({
    dataset: { galleryCard: '', role, style, variant },
  }));
  gallery.append(roleFilter, styleFilter, variantFilter, empty, ...cardNodes);
  return {
    gallery,
    filters: { role: roleFilter, style: styleFilter, variant: variantFilter },
    empty,
    cards: new Map(cards.map(([key], index) => [key, cardNodes[index]])),
  };
}

function makeGalleryHarness(options) {
  const harness = createHarness(options);
  const built = buildGallery();
  harness.document.appendChild(built.gallery);
  harness.gallery = built.gallery;
  harness.filters = built.filters;
  harness.cards = built.cards;
  harness.empty = built.empty;
  return start(harness);
}

test('gallery filters by role, style and variant and toggles empty state', async () => {
  const harness = makeGalleryHarness();

  const visible = () => [...harness.cards.values()]
    .filter(card => !card.hidden).map(card => card.dataset.role + card.dataset.style + card.dataset.variant);

  assert.deepEqual(visible(), ['heros1v1', 'details1v1', 'heros2v2']);

  harness.filters.role.value = 'hero';
  await harness.filters.role.dispatchEvent(makeEvent('change', { target: harness.filters.role }));
  assert.deepEqual(visible(), ['heros1v1', 'heros2v2']);

  harness.filters.style.value = 's1';
  await harness.filters.style.dispatchEvent(makeEvent('change', { target: harness.filters.style }));
  assert.deepEqual(visible(), ['heros1v1']);

  harness.filters.role.value = 'size_chart';
  await harness.filters.role.dispatchEvent(makeEvent('change', { target: harness.filters.role }));
  assert.deepEqual(visible(), []);
  assert.equal(harness.gallery.querySelector('[data-gallery-empty]').hidden, false);

  harness.filters.role.value = '';
  harness.filters.style.value = '';
  await harness.filters.role.dispatchEvent(makeEvent('change', { target: harness.filters.role }));
  await harness.filters.style.dispatchEvent(makeEvent('change', { target: harness.filters.style }));
  assert.deepEqual(visible(), ['heros1v1', 'details1v1', 'heros2v2']);
  assert.equal(harness.gallery.querySelector('[data-gallery-empty]').hidden, true);
});

test('gallery select controls get exactly one change listener', async () => {
  const harness = makeGalleryHarness();
  for (const filter of Object.values(harness.filters)) {
    const change = filter.listeners.get('change') || [];
    assert.equal(change.length, 1, `${filter.dataset.galleryFilter} must have one change listener`);
    assert.equal((filter.listeners.get('click') || []).length, 0, `${filter.dataset.galleryFilter} must not bind click`);
  }

  vm.runInContext(SCRIPT, harness.context, { filename: 'product_detail.js:again' });
  for (const filter of Object.values(harness.filters)) {
    const change = filter.listeners.get('change') || [];
    assert.equal(change.length, 1, 'repeated init must not re-bind change listeners');
  }
});

test('two galleries filter independently', async () => {
  const harness = createHarness();
  const a = buildGallery();
  const b = buildGallery();
  const stray = new FakeElement({
    dataset: { galleryCard: '', role: 'hero', style: 's9', variant: 'v9' },
  });
  harness.document.appendChild(a.gallery);
  harness.document.appendChild(stray);
  harness.document.appendChild(b.gallery);
  start(harness);

  const visible = built => [...built.cards.values()]
    .filter(card => !card.hidden).map(card => card.dataset.role + card.dataset.style + card.dataset.variant);

  assert.deepEqual(visible(a), ['heros1v1', 'details1v1', 'heros2v2']);
  assert.deepEqual(visible(b), ['heros1v1', 'details1v1', 'heros2v2']);
  assert.equal(stray.hidden, false);

  a.filters.role.value = 'hero';
  await a.filters.role.dispatchEvent(makeEvent('change', { target: a.filters.role }));
  assert.deepEqual(visible(a), ['heros1v1', 'heros2v2']);
  assert.deepEqual(visible(b), ['heros1v1', 'details1v1', 'heros2v2']);
  assert.equal(b.empty.hidden, true);
  assert.equal(stray.hidden, false);

  b.filters.style.value = 's1';
  await b.filters.style.dispatchEvent(makeEvent('change', { target: b.filters.style }));
  assert.deepEqual(visible(a), ['heros1v1', 'heros2v2']);
  assert.deepEqual(visible(b), ['heros1v1', 'details1v1']);
  assert.equal(b.empty.hidden, true);

  a.filters.role.value = 'size_chart';
  await a.filters.role.dispatchEvent(makeEvent('change', { target: a.filters.role }));
  assert.deepEqual(visible(a), []);
  assert.equal(a.empty.hidden, false);
  assert.deepEqual(visible(b), ['heros1v1', 'details1v1']);
  assert.equal(b.empty.hidden, true);
  assert.equal(stray.hidden, false);
});

// ── Dialog + focus restore ──────────────────────────────────────────────

function makeDialogHarness(options) {
  const harness = createHarness(options);
  const card = new FakeElement({
    tagName: 'button',
    classes: ['gallery-card'],
    dataset: {
      galleryCard: '',
      role: 'hero',
      style: 's1',
      variant: 'v1',
      title: 'Front view',
      refs: '2',
    },
    attributes: { 'data-dialog-open': '#gallery-dialog' },
    id: 'card-1',
  });
  const cardImage = new FakeElement({
    tagName: 'img',
    attributes: { src: '/media/1.jpg', alt: 'Front view alt' },
  });
  card.appendChild(cardImage);

  const dialog = new FakeElement({
    dataset: { dialog: '' },
    id: 'gallery-dialog',
  });
  const image = new FakeElement({ tagName: 'img', dataset: { galleryDialogImage: '' } });
  const title = new FakeElement({ dataset: { galleryDialogTitle: '' } });
  const role = new FakeElement({ dataset: { galleryDialogRole: '' } });
  const variant = new FakeElement({ dataset: { galleryDialogVariant: '' } });
  const refs = new FakeElement({ dataset: { galleryDialogRefs: '' } });
  const close = new FakeElement({
    tagName: 'button',
    dataset: { dialogClose: '', dialogFocus: '' },
  });
  dialog.append(image, title, role, variant, refs, close);
  dialog.hidden = true;

  const gallery = new FakeElement({ dataset: { gallery: '' } });
  gallery.appendChild(card);
  harness.document.appendChild(gallery);
  harness.document.appendChild(dialog);
  harness.card = card;
  harness.dialog = dialog;
  harness.close = close;
  harness.dialogImage = image;
  return start(harness);
}

test('gallery card opens dialog, fills metadata, focuses inside, Escape restores focus', async () => {
  const harness = makeDialogHarness();
  assert.equal(harness.dialog.hidden, true);

  await harness.card.click();

  assert.equal(harness.dialog.hidden, false);
  assert.equal(harness.dialogImage.getAttribute('src'), '/media/1.jpg');
  assert.equal(harness.dialog.querySelector('[data-gallery-dialog-title]').textContent, 'Front view');
  assert.equal(harness.dialog.querySelector('[data-gallery-dialog-role]').textContent, 'hero');
  assert.equal(harness.dialog.querySelector('[data-gallery-dialog-variant]').textContent, 'v1');
  assert.equal(harness.dialog.querySelector('[data-gallery-dialog-refs]').textContent, '2');
  assert.equal(harness.document.activeElement, harness.close);
  assert.equal(harness.close.focused, true);

  await harness.document.dispatchEvent(makeEvent('keydown', { key: 'Escape' }));

  assert.equal(harness.dialog.hidden, true);
  assert.equal(harness.document.activeElement, harness.card);
  assert.equal(harness.card.focused, true);
});

test('dialog close button hides and returns focus to the trigger', async () => {
  const harness = makeDialogHarness();
  await harness.card.click();
  assert.equal(harness.dialog.hidden, false);

  await harness.close.click();

  assert.equal(harness.dialog.hidden, true);
  assert.equal(harness.document.activeElement, harness.card);
});

// ── Unified confirmation ────────────────────────────────────────────────

test('data-confirm-message blocks submit when declined and allows when confirmed', async () => {
  const harness = createHarness({ confirmResult: false });
  const form = new FakeElement({
    tagName: 'form',
    classes: ['media-xhr-form'],
    attributes: { action: '/api/products/p1/media/replace', 'data-confirm-message': '确认替换？' },
  });
  const styleInput = new FakeElement({
    tagName: 'input',
    attributes: { name: 'style_key' },
    value: 's1',
  });
  form.appendChild(styleInput);
  harness.document.appendChild(form);
  start(harness);

  const declined = makeEvent('submit', { target: form });
  await form.dispatchEvent(declined);
  assert.equal(declined.defaultPrevented, true);
  assert.deepEqual(harness.confirmCalls, ['确认替换？']);
  assert.equal(harness.fetchCalls.length, 0);

  const accepted = makeEvent('submit', { target: form });
  harness.window.confirm = () => true;
  await form.dispatchEvent(accepted);
  assert.equal(accepted.defaultPrevented, true); // XHR handler intercepts natively
  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.fetchCalls[0].url, '/api/products/p1/media/replace');
});

test('data-confirm-message blocks button clicks when declined', async () => {
  const harness = createHarness({ confirmResult: false });
  start(harness);
  const button = new FakeElement({
    tagName: 'button',
    dataset: { confirmMessage: '' },
    attributes: { 'data-confirm-message': '确认归档？' },
  });
  harness.document.appendChild(button);

  const event = makeEvent('click', { target: button });
  await button.dispatchEvent(event);

  assert.equal(event.defaultPrevented, true);
  assert.deepEqual(harness.confirmCalls, ['确认归档？']);
});

// ── Migrated behaviors: folded, style/variant, media XHR ────────────────

test('folded sections toggle open class on click', async () => {
  const harness = createHarness();
  const folded = new FakeElement({ classes: ['folded'] });
  harness.document.appendChild(folded);
  start(harness);

  await folded.click();
  assert.equal(folded.classList.contains('open'), true);
  await folded.click();
  assert.equal(folded.classList.contains('open'), false);
});

function makeStyleVariantHarness(options) {
  const harness = createHarness(options);
  const group = new FakeElement({ dataset: { style: 's1' }, classes: ['style-group'] });
  const styleTab = new FakeElement({
    tagName: 'a',
    dataset: { style: 's1' },
    classes: ['style-tab'],
  });
  const variantTab1 = new FakeElement({
    tagName: 'a',
    dataset: { variant: 'v1' },
    classes: ['variant-tab'],
  });
  const variantTab2 = new FakeElement({
    tagName: 'a',
    dataset: { variant: 'v2' },
    classes: ['variant-tab'],
  });
  const variantGroup1 = new FakeElement({ dataset: { variant: 'v1' }, classes: ['variant-group'] });
  const variantGroup2 = new FakeElement({ dataset: { variant: 'v2' }, classes: ['variant-group'] });
  variantGroup2.style.display = 'none';
  group.append(variantTab1, variantTab2, variantGroup1, variantGroup2);
  harness.document.appendChild(styleTab);
  harness.document.appendChild(group);
  harness.group = group;
  harness.styleTab = styleTab;
  harness.variantTab2 = variantTab2;
  harness.variantGroup2 = variantGroup2;
  return start(harness);
}

test('style/variant switching updates hash and keeps section param', async () => {
  const harness = makeStyleVariantHarness({ hash: '#section=detail-media' });

  await harness.styleTab.click();
  await harness.variantTab2.click();

  const params = hashParams(harness.window.location.hash);
  assert.equal(params.style, 's1');
  assert.equal(params.variant, 'v2');
  assert.equal(params.section, 'detail-media');
  assert.equal(harness.variantGroup2.style.display, '');
});

test('media-xhr-form submits via fetch, reloads selection and reports errors', async () => {
  const harness = createHarness();
  const form = new FakeElement({
    tagName: 'form',
    classes: ['media-xhr-form'],
    attributes: { action: '/api/products/p1/media/replace' },
  });
  const styleInput = new FakeElement({
    tagName: 'input',
    attributes: { name: 'style_key' },
    value: 's1',
  });
  form.appendChild(styleInput);
  harness.document.appendChild(form);
  start(harness);

  const event = makeEvent('submit', { target: form });
  await form.dispatchEvent(event);

  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.fetchCalls[0].url, '/api/products/p1/media/replace');
  assert.equal(harness.fetchCalls[0].options.method, 'POST');
  assert.equal(harness.reloadCalls.length, 1);
  const params = hashParams(harness.window.location.hash);
  assert.equal(params.style, 's1');
  // The busy flag intentionally stays set until the page reload completes,
  // which blocks concurrent mutations during the reload window.
  assert.equal(harness.window.__mediaMutationBusy, true);
});

test('media-xhr-form failure keeps busy flag clear and shows error state', async () => {
  const harness = createHarness({ fetchOk: false });
  const form = new FakeElement({
    tagName: 'form',
    classes: ['media-xhr-form'],
    attributes: { action: '/api/products/p1/media/replace' },
  });
  const status = new FakeElement({ classes: ['media-status'] });
  form.appendChild(status);
  harness.document.appendChild(form);
  start(harness);

  const event = makeEvent('submit', { target: form });
  await form.dispatchEvent(event);

  assert.equal(harness.fetchCalls.length, 1);
  assert.equal(harness.reloadCalls.length, 0);
  assert.equal(harness.window.__mediaMutationBusy, false);
  assert.equal(status.textContent, 'rejected');
  assert.equal(status.dataset.state, 'error');
});
