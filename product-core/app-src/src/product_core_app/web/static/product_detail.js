/* Product detail interaction layer.
 *
 * Single entry point for detail-page behavior: six-zone tabs, style/variant
 * switching, folded sections, gallery filters, dialogs, unified
 * confirmations, media XHR forms, hero version previews and detail pointer
 * sorting with failure rollback. The file is safe to include before or
 * after DOMContentLoaded, never throws when a section is missing from the
 * DOM, and repeated initialization does not re-bind listeners.
 */
(function () {
  'use strict';

  var INIT_KEY = '__productDetailUIInitialized';
  var GLOBAL = typeof globalThis !== 'undefined' ? globalThis
    : (typeof window !== 'undefined' ? window
      : (typeof self !== 'undefined' ? self : null));

  // ── Small DOM/utility helpers ─────────────────────────────────────────
  function each(list, callback) {
    if (!list) return;
    if (typeof list.forEach === 'function') {
      list.forEach(callback);
      return;
    }
    Array.prototype.forEach.call(list, callback);
  }

  function setAttribute(element, name, value) {
    if (element && typeof element.setAttribute === 'function') {
      element.setAttribute(name, value);
    }
  }

  function getAttribute(element, name) {
    if (element && typeof element.getAttribute === 'function') {
      return element.getAttribute(name);
    }
    return null;
  }

  function later(callback, delay) {
    if (typeof callback === 'function' && window.setTimeout) {
      window.setTimeout(callback, delay || 0);
    }
  }

  // ── Hash helpers (section + style + variant + unknown params) ─────────
  function parseHashParams(hash) {
    var params = {};
    var raw = String(hash || '').replace(/^#/, '');
    if (!raw) return params;
    raw.split('&').forEach(function (pair) {
      if (!pair) return;
      var index = pair.indexOf('=');
      var key = index === -1 ? pair : pair.slice(0, index);
      var value = index === -1 ? '' : pair.slice(index + 1);
      if (!key) return;
      try { key = decodeURIComponent(key); } catch (_) {}
      try { value = decodeURIComponent(value); } catch (_) {}
      params[key] = value;
    });
    return params;
  }

  function serializeHashParams(params) {
    return Object.keys(params).map(function (key) {
      return encodeURIComponent(key) + '=' + encodeURIComponent(params[key]);
    }).join('&');
  }

  function readHashParams() {
    var hash = window.location && window.location.hash ? window.location.hash : '';
    return parseHashParams(hash);
  }

  function updateHashParams(params) {
    var hash = '#' + serializeHashParams(params);
    try {
      if (window.history && typeof window.history.replaceState === 'function') {
        window.history.replaceState(null, '', hash);
        return;
      }
    } catch (_) {}
    try {
      if (window.location) window.location.hash = hash;
    } catch (_) {}
  }

  function getSessionStateKey() {
    var path = window.location && window.location.pathname ? window.location.pathname : '';
    return 'product-browser:view:' + path;
  }

  function getSavedStyleVariantState() {
    var hashState = readHashParams();
    if (hashState.style || hashState.variant) {
      return { style: hashState.style || '', variant: hashState.variant || '' };
    }
    try {
      var raw = window.sessionStorage.getItem(getSessionStateKey());
      if (!raw) return { style: '', variant: '' };
      var parsed = JSON.parse(raw);
      return {
        style: parsed.style || '',
        variant: parsed.variant || '',
      };
    } catch (_) {
      return { style: '', variant: '' };
    }
  }

  // ── Collaborator implementations ──────────────────────────────────────
  // These are installed on window only when no implementation exists yet,
  // so embedding pages or tests may supply their own. Behavior code calls
  // them by bare name through the global scope.
  function rememberSelectionImpl(style, variant) {
    if (!style && !variant) return;
    var params = readHashParams();
    if (style) params.style = style;
    else delete params.style;
    if (variant) params.variant = variant;
    else delete params.variant;
    updateHashParams(params);
    try {
      window.sessionStorage.setItem(getSessionStateKey(), JSON.stringify({
        style: style || '',
        variant: variant || '',
      }));
    } catch (_) {}
  }

  function reloadToSelectionImpl(style, variant) {
    rememberSelection(style, variant);
    if (window.location && typeof window.location.reload === 'function') {
      window.location.reload();
    }
  }

  async function readErrorImpl(resp, fallback) {
    try {
      const data = await resp.json();
      const detail = data && data.detail;
      if (detail && typeof detail === 'object') {
        if (detail.message !== undefined && detail.message !== null) {
          return String(detail.message);
        }
        try {
          return JSON.stringify(detail) || fallback;
        } catch (_) {
          return fallback;
        }
      }
      return detail || fallback;
    } catch (_) {
      return fallback;
    }
  }

  function installCollaborator(name, implementation) {
    if (!GLOBAL || typeof GLOBAL[name] === 'function') return;
    try { GLOBAL[name] = implementation; } catch (_) {}
    if (window && window !== GLOBAL && typeof window[name] !== 'function') {
      try { window[name] = implementation; } catch (_) {}
    }
  }

  // ── Six-zone section tabs ─────────────────────────────────────────────
  // Consumes [data-product-tabs] tablists with [data-product-tab] buttons
  // and [data-product-panel] panels. Default section is product-data; the
  // URL hash section parameter is updated on switch while style, variant
  // and unknown parameters are preserved.
  function initSectionTabs() {
    each(document.querySelectorAll('[data-product-tabs]'), function (tablist) {
      if (!tablist || typeof tablist.querySelectorAll !== 'function') return;
      var tabs = Array.from(tablist.querySelectorAll('[data-product-tab]') || []);
      var panels = Array.from(document.querySelectorAll('[data-product-panel]') || []);
      if (!tabs.length || !panels.length) return;

      var available = new Set(tabs.map(function (tab) { return tab.dataset.productTab; }));
      var fallbackSection = available.has('product-data') ? 'product-data' : tabs[0].dataset.productTab;

      function selectSection(requested, options) {
        var settings = options || {};
        var section = available.has(requested) ? requested : fallbackSection;
        var selectedTab = null;
        tabs.forEach(function (tab) {
          var selected = tab.dataset.productTab === section;
          setAttribute(tab, 'aria-selected', selected ? 'true' : 'false');
          tab.tabIndex = selected ? 0 : -1;
          if (selected) selectedTab = tab;
        });
        panels.forEach(function (panel) {
          panel.hidden = panel.dataset.productPanel !== section;
        });
        if (settings.focus && selectedTab && typeof selectedTab.focus === 'function') {
          selectedTab.focus();
        }
        if (settings.hash !== false) {
          var params = readHashParams();
          params.section = section;
          updateHashParams(params);
        }
      }

      var params = readHashParams();
      var initial = fallbackSection;
      if (params.section && available.has(params.section)) initial = params.section;
      selectSection(initial, { hash: false });

      tabs.forEach(function (tab, index) {
        if (typeof tab.addEventListener !== 'function') return;
        tab.addEventListener('click', function (event) {
          event.preventDefault();
          selectSection(tab.dataset.productTab, { focus: true });
        });
        tab.addEventListener('keydown', function (event) {
          var targetIndex = null;
          if (event.key === 'ArrowRight') targetIndex = (index + 1) % tabs.length;
          if (event.key === 'ArrowLeft') targetIndex = (index - 1 + tabs.length) % tabs.length;
          if (event.key === 'Home') targetIndex = 0;
          if (event.key === 'End') targetIndex = tabs.length - 1;
          if (targetIndex === null) return;
          event.preventDefault();
          selectSection(tabs[targetIndex].dataset.productTab, { focus: true });
        });
      });
    });
  }

  // ── Style / variant switching ─────────────────────────────────────────
  function findByDataset(root, selector, key, value) {
    return Array.from(root.querySelectorAll(selector))
      .find(element => element.dataset[key] === value) || null;
  }

  function selectStyle(style) {
    each(document.querySelectorAll('.style-tab'), function (tab) {
      if (typeof tab.classList.toggle === 'function') {
        tab.classList.toggle('active', tab.dataset.style === style);
      }
    });
    each(document.querySelectorAll('.style-group'), function (group) {
      if (group.style) group.style.display = group.dataset.style === style ? '' : 'none';
    });
    var activeGroup = findByDataset(document, '.style-group', 'style', style);
    if (activeGroup) {
      var firstVariantTab = activeGroup.querySelector('.variant-tab');
      if (firstVariantTab) {
        if (typeof firstVariantTab.click === 'function') firstVariantTab.click();
      } else {
        var firstVariantGroup = activeGroup.querySelector('.variant-group');
        rememberSelection(style, firstVariantGroup ? firstVariantGroup.dataset.variant : '');
      }
    }
  }

  function selectVariant(tab, variant) {
    var parentGroup = tab && typeof tab.closest === 'function' ? tab.closest('.style-group') : null;
    var style = parentGroup ? parentGroup.dataset.style || '' : '';
    var scope = parentGroup || document;
    each(scope.querySelectorAll('.variant-tab'), function (candidate) {
      if (typeof candidate.classList.toggle === 'function') {
        candidate.classList.toggle('active', candidate === tab);
      }
    });
    each(scope.querySelectorAll('.variant-group'), function (group) {
      if (group.style) group.style.display = group.dataset.variant === variant ? '' : 'none';
    });
    rememberSelection(style, variant);
  }

  function restoreStyleVariantFromHash() {
    var state = getSavedStyleVariantState();
    if (!state.style && !state.variant) return;

    var styleTab = findByDataset(document, '.style-tab', 'style', state.style);
    if (styleTab) {
      if (typeof styleTab.click === 'function') styleTab.click();
      if (state.variant) {
        later(function () {
          var variantTab = findByDataset(document, '.variant-tab', 'variant', state.variant);
          if (variantTab && typeof variantTab.click === 'function') variantTab.click();
        }, 10);
      }
      return;
    }

    var styleGroup = findByDataset(document, '.style-group', 'style', state.style)
      || document.querySelector('.style-group');
    if (!styleGroup) return;

    each(document.querySelectorAll('.style-group'), function (group) {
      if (group.style) group.style.display = group === styleGroup ? '' : 'none';
    });
    var variantTab = findByDataset(styleGroup, '.variant-tab', 'variant', state.variant);
    if (variantTab) {
      if (typeof variantTab.click === 'function') variantTab.click();
      return;
    }
    var variantGroup = findByDataset(styleGroup, '.variant-group', 'variant', state.variant)
      || styleGroup.querySelector('.variant-group');
    if (variantGroup) {
      each(styleGroup.querySelectorAll('.variant-group'), function (group) {
        if (group.style) group.style.display = group === variantGroup ? '' : 'none';
      });
      rememberSelection(styleGroup.dataset.style || '', variantGroup.dataset.variant || '');
    }
  }

  function getCurrentSelection() {
    var activeStyleTab = document.querySelector('.style-tab.active');
    var visibleStyleGroup = null;
    each(document.querySelectorAll('.style-group'), function (group) {
      if (!visibleStyleGroup && group.style && group.style.display !== 'none') {
        visibleStyleGroup = group;
      }
    });
    var style = (activeStyleTab && activeStyleTab.dataset.style)
      || (visibleStyleGroup && visibleStyleGroup.dataset.style)
      || '';

    var scope = visibleStyleGroup || document;
    var activeVariantTab = scope.querySelector('.variant-tab.active');
    var visibleVariantGroup = null;
    each(scope.querySelectorAll('.variant-group'), function (group) {
      if (!visibleVariantGroup && group.style && group.style.display !== 'none') {
        visibleVariantGroup = group;
      }
    });
    var variant = (activeVariantTab && activeVariantTab.dataset.variant)
      || (visibleVariantGroup && visibleVariantGroup.dataset.variant)
      || '';

    return { style: style, variant: variant };
  }

  function initStyleVariantSwitching() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var styleTab = target.closest('.style-tab');
      if (styleTab) {
        event.preventDefault();
        selectStyle(styleTab.dataset.style);
        return;
      }
      var variantTab = target.closest('.variant-tab');
      if (variantTab) {
        event.preventDefault();
        selectVariant(variantTab, variantTab.dataset.variant);
      }
    });

    each(document.querySelectorAll('.style-group'), function (group) {
      var firstVariantTab = group.querySelector('.variant-tab');
      if (firstVariantTab && typeof firstVariantTab.click === 'function') {
        later(function () {
          var params = readHashParams();
          if (!params.style && !params.variant) firstVariantTab.click();
        }, 0);
      }
    });

    later(restoreStyleVariantFromHash, 20);
  }

  // ── Folded sections ───────────────────────────────────────────────────
  function initFoldedSections() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var folded = target.closest('.folded');
      if (!folded) return;
      if (typeof folded.classList.toggle === 'function') folded.classList.toggle('open');
    });
  }

  // ── Gallery filters (role / style / variant) ──────────────────────────
  // [data-gallery] is the only gallery root. Each root owns its own filter
  // state, cards and empty node; a [data-gallery-filters] container is only
  // a wrapper inside a root, never an additional host.
  function readFilterValue(control) {
    var tagName = control.tagName ? String(control.tagName).toLowerCase() : '';
    if ((tagName === 'select' || tagName === 'input') && control.value !== undefined) {
      return String(control.value);
    }
    var explicit = getAttribute(control, 'data-filter-value');
    if (explicit !== null && explicit !== undefined) return explicit;
    if (control.value !== undefined) return String(control.value);
    return '';
  }

  function cardFilterValue(card, dimension) {
    var explicit = getAttribute(card, 'data-gallery-' + dimension);
    if (explicit === null || explicit === undefined) {
      explicit = getAttribute(card, 'data-' + dimension);
    }
    if (explicit === null || explicit === undefined) {
      explicit = card.dataset[dimension] || '';
    }
    return explicit;
  }

  function applyGalleryFilters(gallery, state) {
    var visible = 0;
    each(gallery.querySelectorAll('[data-gallery-card]'), function (card) {
      var show = ['role', 'style', 'variant'].every(function (dimension) {
        var expected = state[dimension];
        if (!expected) return true;
        return cardFilterValue(card, dimension) === expected;
      });
      card.hidden = !show;
      if (show) visible += 1;
    });
    each(gallery.querySelectorAll('[data-gallery-empty]'), function (empty) {
      empty.hidden = visible > 0;
    });
  }

  function initGalleryFilters() {
    each(document.querySelectorAll('[data-gallery]'), function (gallery) {
      var state = { role: '', style: '', variant: '' };
      each(gallery.querySelectorAll('[data-gallery-filter]'), function (control) {
        var dimension = getAttribute(control, 'data-gallery-filter');
        if (!dimension || !Object.prototype.hasOwnProperty.call(state, dimension)) return;
        if (typeof control.addEventListener !== 'function') return;
        var apply = function () {
          state[dimension] = readFilterValue(control);
          applyGalleryFilters(gallery, state);
        };
        var tagName = control.tagName ? String(control.tagName).toLowerCase() : '';
        if (tagName === 'select' || tagName === 'input') {
          control.addEventListener('change', apply);
        } else {
          control.addEventListener('click', apply);
        }
      });
    });
  }

  // ── Gallery dialog (native <dialog data-gallery-dialog>) ──────────────
  function initGalleryDialogs() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var openButton = target.closest('[data-gallery-open]');
      if (!openButton) return;
      event.preventDefault();
      var card = openButton.closest('[data-gallery-card]');
      if (!card) return;
      var dialog = card.querySelector('[data-gallery-dialog]');
      if (!dialog) return;
      dialog.__galleryTrigger = openButton;
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
    });

    document.addEventListener('close', function (event) {
      var dialog = event.target;
      if (!dialog || typeof dialog.matches !== 'function'
        || !dialog.matches('[data-gallery-dialog]')) return;
      var trigger = dialog.__galleryTrigger;
      if (trigger && typeof trigger.focus === 'function') trigger.focus();
    }, true);
  }

  // ── Dialogs (gallery viewer, focus restore) ───────────────────────────
  function findDialog(selector) {
    if (!selector) return null;
    try {
      return document.querySelector(selector);
    } catch (_) {
      return null;
    }
  }

  function firstFocusable(dialog) {
    var primary = dialog.querySelector('[data-dialog-focus], button, a, input, select, textarea');
    if (primary) return primary;
    var fallback = null;
    each(dialog.querySelectorAll('[tabindex]'), function (element) {
      if (fallback) return;
      var raw = getAttribute(element, 'tabindex');
      if (String(raw) !== '-1') fallback = element;
    });
    return fallback;
  }

  function populateGalleryDialog(card, dialog) {
    var image = dialog.querySelector('[data-gallery-dialog-image]');
    if (image) {
      var cardImage = card.querySelector('img');
      var src = getAttribute(cardImage, 'src') || getAttribute(card, 'data-src') || '';
      if (src) {
        setAttribute(image, 'src', src);
        setAttribute(image, 'alt', getAttribute(cardImage, 'alt') || getAttribute(card, 'data-title') || '');
        image.hidden = false;
      } else {
        image.hidden = true;
      }
    }
    var title = dialog.querySelector('[data-gallery-dialog-title]');
    if (title) title.textContent = getAttribute(card, 'data-title') || '';
    var role = dialog.querySelector('[data-gallery-dialog-role]');
    if (role) role.textContent = getAttribute(card, 'data-role') || '';
    var style = dialog.querySelector('[data-gallery-dialog-style]');
    if (style) style.textContent = getAttribute(card, 'data-style') || '';
    var variant = dialog.querySelector('[data-gallery-dialog-variant]');
    if (variant) variant.textContent = getAttribute(card, 'data-variant') || '';
    var refs = dialog.querySelector('[data-gallery-dialog-refs]');
    if (refs) refs.textContent = getAttribute(card, 'data-refs') || '';
  }

  function openDialog(dialog, trigger) {
    dialog.__returnFocus = document.activeElement || trigger;
    dialog.__lastTrigger = trigger;
    dialog.hidden = false;
    setAttribute(dialog, 'aria-hidden', 'false');
    var focusTarget = firstFocusable(dialog);
    if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus();
  }

  function closeDialog(dialog) {
    dialog.hidden = true;
    setAttribute(dialog, 'aria-hidden', 'true');
    var returnFocus = dialog.__returnFocus || dialog.__lastTrigger;
    if (returnFocus && typeof returnFocus.focus === 'function') returnFocus.focus();
  }

  function initDialogs() {
    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var trigger = target.closest('[data-dialog-open]');
      if (!trigger) return;
      event.preventDefault();
      var dialog = findDialog(getAttribute(trigger, 'data-dialog-open'));
      if (!dialog) return;
      if (typeof trigger.matches === 'function' && trigger.matches('[data-gallery-card]')) {
        populateGalleryDialog(trigger, dialog);
      }
      openDialog(dialog, trigger);
    });

    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var closeButton = target.closest('[data-dialog-close]');
      if (!closeButton) return;
      event.preventDefault();
      var dialog = closeButton.closest('[data-dialog]');
      if (dialog) closeDialog(dialog);
    });

    document.addEventListener('keydown', function (event) {
      if (!event.key || event.key !== 'Escape') return;
      var open = null;
      each(document.querySelectorAll('[data-dialog]'), function (dialog) {
        if (!open && !dialog.hidden) open = dialog;
      });
      if (open) {
        event.preventDefault();
        closeDialog(open);
      }
    });
  }

  // ── Unified confirmation (data-confirm-message) ───────────────────────
  function initConfirmMessages() {
    document.addEventListener('submit', function (event) {
      var target = event.target;
      var message = target ? getAttribute(target, 'data-confirm-message') : null;
      if (!message) return;
      if (typeof window.confirm !== 'function' || !window.confirm(message)) {
        event.preventDefault();
        if (typeof event.stopImmediatePropagation === 'function') {
          event.stopImmediatePropagation();
        }
      }
    }, true);

    document.addEventListener('click', function (event) {
      var target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      var element = target.closest('a[data-confirm-message], button[data-confirm-message]');
      if (!element) return;
      var message = getAttribute(element, 'data-confirm-message');
      if (message && (typeof window.confirm !== 'function' || !window.confirm(message))) {
        event.preventDefault();
      }
    });
  }

  // ── Media XHR form interception ───────────────────────────────────────
  function setFormSubmitting(form, submitting, message) {
    form.dataset.submitting = submitting ? 'true' : 'false';
    if (typeof form.classList.toggle === 'function') {
      form.classList.toggle('submitting', submitting);
    }
    each(form.querySelectorAll('button, input, select'), function (control) {
      control.disabled = submitting;
    });
    var status = form.querySelector('.media-status');
    if (status) {
      status.textContent = message || '';
      status.dataset.state = submitting ? 'saving' : '';
    }
  }

  function getMediaStatus(form) {
    var status = form.querySelector('.media-status');
    if (status) return status;
    if (typeof document.createElement !== 'function') return null;
    status = document.createElement('span');
    status.className = 'media-status';
    if (typeof form.appendChild === 'function') form.appendChild(status);
    return status;
  }

  function setMediaError(form, message) {
    var status = getMediaStatus(form);
    if (status) {
      status.textContent = message;
      status.dataset.state = 'error';
    }
  }

  async function handleMediaXhrSubmit(event) {
    event.preventDefault();
    var form = event.currentTarget || event.target;
    if (!form || form.dataset.submitting === 'true' || window.__mediaMutationBusy) return;
    var fd = new FormData(form);
    var current = getCurrentSelection();
    var style = (typeof fd.get === 'function' && fd.get('style_key')) || current.style;
    var variant = (typeof fd.get === 'function' && fd.get('variant_key')) || current.variant;
    rememberSelection(style, variant);
    window.__mediaMutationBusy = true;
    setFormSubmitting(form, true, 'Saving...');
    try {
      var resp = await fetch(form.action, { method: 'POST', body: fd });
      if (!resp.ok) {
        var detail = await readError(resp, resp.statusText);
        throw new Error(detail);
      }
      reloadToSelection(style, variant);
    } catch (err) {
      setFormSubmitting(form, false);
      setMediaError(form, (err && err.message) || 'Operation failed');
      window.__mediaMutationBusy = false;
      var file = form.querySelector('input[type="file"]');
      if (file && typeof file.hasAttribute === 'function'
        && file.hasAttribute('auto-submit-replace')) {
        file.value = '';
      }
    }
  }

  function initMediaXhrForms() {
    each(document.querySelectorAll('.media-xhr-form'), function (form) {
      if (typeof form.addEventListener !== 'function') return;
      form.addEventListener('submit', handleMediaXhrSubmit);
    });
  }

  function initAutoSubmitReplace() {
    each(document.querySelectorAll('input[auto-submit-replace]'), function (input) {
      if (typeof input.addEventListener !== 'function') return;
      input.addEventListener('change', function () {
        if (this.files && this.files.length && this.form
          && typeof this.form.requestSubmit === 'function') {
          this.form.requestSubmit();
        }
      });
    });
  }

  // ── Hero version create forms (name gate + file preview) ──────────────
  function initHeroVersionCreateForms() {
    each(document.querySelectorAll('.hero-version-create-form'), function (form) {
      if (!form || typeof form.querySelector !== 'function'
        || typeof form.querySelectorAll !== 'function') return;
      var nameInput = form.querySelector('input[name="name"]');
      var fileInputs = Array.from(form.querySelectorAll('input[type="file"][name="uploads"]') || []);
      var submit = form.querySelector('button[type="submit"]');
      if (!nameInput || !submit || !fileInputs.length) {
        if (submit) submit.disabled = true;
        return;
      }

      function updateSubmitState() {
        var hasName = String(nameInput.value || '').trim().length > 0;
        var hasEveryFile = fileInputs.every(function (input) {
          return input.files && input.files.length === 1;
        });
        submit.disabled = !(hasName && hasEveryFile);
      }

      function revokePreviewUrl(input) {
        if (!input.__heroVersionPreviewUrl) return;
        if (window.URL && typeof window.URL.revokeObjectURL === 'function') {
          window.URL.revokeObjectURL(input.__heroVersionPreviewUrl);
        }
        input.__heroVersionPreviewUrl = '';
      }

      function updateFileRow(input) {
        var file = input.files && input.files.length === 1 ? input.files[0] : null;
        var row = typeof input.closest === 'function'
          ? input.closest('.hero-version-upload-row')
          : null;
        var status = row && typeof row.querySelector === 'function'
          ? row.querySelector('.hero-version-file-status')
          : null;
        if (status) {
          status.textContent = file ? ((file.name || 'Selected file') + ' · Ready') : 'Image required';
          if (status.dataset) status.dataset.state = file ? 'ready' : '';
        }

        revokePreviewUrl(input);
        if (!file || !row || !window.URL
          || typeof window.URL.createObjectURL !== 'function'
          || typeof document.createElement !== 'function') return;

        try {
          var previewUrl = window.URL.createObjectURL(file);
          var preview = typeof row.querySelector === 'function'
            ? row.querySelector('.hero-version-new-preview')
            : null;
          if (!preview) {
            preview = document.createElement('img');
            preview.className = 'hero-version-new-preview';
            preview.alt = 'New hero preview';
            var currentPreview = typeof row.querySelector === 'function'
              ? row.querySelector('img')
              : null;
            var previewHost = (currentPreview && currentPreview.parentElement)
              || (row.children && row.children[1])
              || row;
            if (previewHost.classList) previewHost.classList.add('hero-version-preview-stack');
            if (typeof previewHost.appendChild !== 'function') {
              window.URL.revokeObjectURL(previewUrl);
              return;
            }
            previewHost.appendChild(preview);
          }
          preview.src = previewUrl;
          preview.hidden = false;
          input.__heroVersionPreviewUrl = previewUrl;
        } catch (_) {
          // Preview support is optional and never blocks a valid upload.
        }
      }

      if (typeof nameInput.addEventListener === 'function') {
        nameInput.addEventListener('input', updateSubmitState);
        nameInput.addEventListener('change', updateSubmitState);
      }
      fileInputs.forEach(function (input) {
        if (input && typeof input.addEventListener === 'function') {
          input.addEventListener('change', function () {
            updateFileRow(input);
            updateSubmitState();
          });
        }
      });
      updateSubmitState();
    });
  }

  // ── Detail pointer sorting with failure rollback ──────────────────────
  function detailItems(strip) {
    return Array.from(strip.querySelectorAll('.media-item-wrap[data-asset-key]'));
  }

  function detailOrder(strip) {
    return detailItems(strip).map(item => item.dataset.assetKey);
  }

  function detailAddCard(strip) {
    return strip.querySelector('.detail-add-card[data-detail-add-card]');
  }

  function restoreDetailOrder(strip, assetKeys) {
    const byKey = new Map(detailItems(strip).map(item => [item.dataset.assetKey, item]));
    const addCard = detailAddCard(strip);
    assetKeys.forEach(key => {
      const item = byKey.get(key);
      if (!item) return;
      if (addCard) strip.insertBefore(item, addCard);
      else strip.append(item);
    });
  }

  function safeMediaStatusMessage(value, fallback) {
    let message = value === undefined || value === null ? '' : String(value);
    message = message.split(/\r?\n/, 1)[0].replace(/\s+/g, ' ').trim();
    if (!message || /^traceback\b/i.test(message)) return fallback;
    message = message
      .replace(/(?:file:\/\/)?\/(?:[^/\s]+\/)+[^,\s;:)]+/g, '[path]')
      .replace(/[A-Za-z]:\\(?:[^\\\s]+\\)+[^,\s;:)]+/g, '[path]');
    if (message.length > 240) message = message.slice(0, 237) + '...';
    return message || fallback;
  }

  async function persistDetailOrder(strip, orderedKeys, previousKeys) {
    if (window.__mediaMutationBusy) return false;
    const styleKey = strip.dataset.styleKey;
    const variantKey = strip.dataset.variantKey;
    const originalKeys = previousKeys || detailOrder(strip);
    const status = strip.parentElement.querySelector('.detail-sort-status');
    window.__mediaMutationBusy = true;
    strip.classList.add('submitting');
    if (status) {
      status.textContent = 'Saving order...';
      status.dataset.state = 'saving';
    }
    const fd = new FormData();
    fd.append('style_key', styleKey);
    fd.append('variant_key', variantKey);
    fd.append('role', 'detail');
    fd.append('asset_keys', orderedKeys.join(','));
    rememberSelection(styleKey, variantKey);
    try {
      const page = document.querySelector('.detail-layout[data-product-key]');
      if (!page) throw new Error('Product key is unavailable');
      const reorderUrl = '/api/products/' + encodeURIComponent(page.dataset.productKey)
        + '/media/reorder-variant';
      const resp = await fetch(reorderUrl, {
        method: 'POST', body: fd,
      });
      if (!resp.ok) throw new Error(await readError(resp, resp.statusText));
      strip.classList.remove('submitting');
      if (status) {
        status.textContent = 'Order saved';
        status.dataset.state = 'saved';
      }
      window.__mediaMutationBusy = false;
      return true;
    } catch (err) {
      restoreDetailOrder(strip, originalKeys);
      strip.classList.remove('submitting');
      if (status) {
        const message = safeMediaStatusMessage(
          err && err.message,
          'Order could not be saved.',
        );
        status.textContent = 'Save failed. Order restored. ' + message;
        status.dataset.state = 'error';
      }
      window.__mediaMutationBusy = false;
      return false;
    }
  }

  function pointerInsertIndex(strip, dragged, clientX) {
    const candidates = detailItems(strip).filter(item => item !== dragged);
    if (!candidates.length) return 0;

    const addCard = detailAddCard(strip);
    const addRect = addCard && addCard.getBoundingClientRect();
    if (addRect && clientX >= addRect.left && clientX <= addRect.right) {
      return candidates.length;
    }

    for (let index = 0; index < candidates.length; index += 1) {
      const rect = candidates[index].getBoundingClientRect();
      const midpoint = rect.left + rect.width / 2;
      if (midpoint > clientX) return index;
    }
    return candidates.length;
  }

  function pointerTargetIsExcluded(target) {
    return Boolean(target && target.closest && target.closest(
      'input,button,select,textarea,label,form,a,[contenteditable]'
    ));
  }

  function pointerSortSource(item, target) {
    if (!target || !item.contains(target) || pointerTargetIsExcluded(target)) return null;
    const source = target.closest && target.closest('img,.drag-handle');
    return source && item.contains(source) ? source : null;
  }

  function sameDetailOrder(left, right) {
    return left.length === right.length
      && left.every((key, index) => key === right[index]);
  }

  function initDetailPointerSort() {
    const pointerEventsSupported = Boolean(window.PointerEvent);
    document.querySelectorAll('.detail-sortable').forEach(strip => {
      let dragged = null;
      let gestureType = null;
      let gestureId = null;
      let startX = 0;
      let startY = 0;
      let dragOriginalKeys = null;
      let active = false;
      let finishing = false;
      let submitted = false;
      let pointerCaptureTarget = null;

      function captureGesturePointer(item, event) {
        if (gestureType !== 'pointer' || event.pointerId === undefined) return;
        const captureTarget = typeof strip.setPointerCapture === 'function'
          ? strip
          : (typeof item.setPointerCapture === 'function' ? item : null);
        if (!captureTarget) return;
        try {
          captureTarget.setPointerCapture(event.pointerId);
          pointerCaptureTarget = captureTarget;
        } catch (_) {
          pointerCaptureTarget = null;
        }
      }

      function releaseGesturePointer() {
        const captureTarget = pointerCaptureTarget;
        const pointerId = gestureId;
        pointerCaptureTarget = null;
        if (!captureTarget || pointerId === null
          || typeof captureTarget.releasePointerCapture !== 'function') return;
        try {
          if (typeof captureTarget.hasPointerCapture !== 'function'
            || captureTarget.hasPointerCapture(pointerId)) {
            captureTarget.releasePointerCapture(pointerId);
          }
        } catch (_) {}
      }

      function resetGesture(item) {
        const currentItem = item || dragged;
        finishing = true;
        if (currentItem) currentItem.classList.remove('pointer-dragging');
        releaseGesturePointer();
        dragged = null;
        gestureType = null;
        gestureId = null;
        startX = 0;
        startY = 0;
        dragOriginalKeys = null;
        active = false;
        submitted = false;
        finishing = false;
      }

      function restoreCancelledGesture(event, type) {
        if (!dragged || finishing || submitted) return;
        if (event && (gestureType !== type
          || (type === 'pointer' && gestureId !== event.pointerId))) return;
        if (dragOriginalKeys) restoreDetailOrder(strip, dragOriginalKeys);
        resetGesture();
      }

      function moveDraggedItem(event) {
        const candidates = detailItems(strip).filter(item => item !== dragged);
        const addCard = detailAddCard(strip);
        if (!addCard) return;
        const insertIndex = pointerInsertIndex(strip, dragged, event.clientX);
        const anchor = candidates[insertIndex] || addCard;
        strip.insertBefore(dragged, anchor);
      }

      function isCurrentGesture(event, type) {
        if (!dragged || gestureType !== type || finishing || submitted) return false;
        return type !== 'pointer' || gestureId === event.pointerId;
      }

      function startGesture(item, event, type) {
        if (event.button !== 0 || window.__mediaMutationBusy || dragged || finishing) return;
        if (!pointerSortSource(item, event.target)) return;
        dragged = item;
        gestureType = type;
        gestureId = type === 'pointer' ? event.pointerId : 'mouse';
        startX = event.clientX;
        startY = event.clientY;
        dragOriginalKeys = detailOrder(strip);
        active = false;
        submitted = false;
        event.preventDefault();
        captureGesturePointer(item, event);
      }

      function moveGesture(event, type) {
        if (!isCurrentGesture(event, type)) return;
        if (window.__mediaMutationBusy) {
          if (dragOriginalKeys) restoreDetailOrder(strip, dragOriginalKeys);
          resetGesture();
          return;
        }
        if (!active) {
          const distance = Math.hypot(event.clientX - startX, event.clientY - startY);
          if (distance < 5) return;
          active = true;
          dragged.classList.add('pointer-dragging');
        }
        event.preventDefault();
        moveDraggedItem(event);
      }

      async function finishGesture(event, type) {
        if (!isCurrentGesture(event, type)) return;
        const item = dragged;
        finishing = true;
        releaseGesturePointer();
        if (!active) {
          resetGesture(item);
          return;
        }
        event.preventDefault();
        const originalKeys = dragOriginalKeys ? [...dragOriginalKeys] : detailOrder(strip);
        if (window.__mediaMutationBusy) {
          restoreDetailOrder(strip, originalKeys);
          resetGesture(item);
          return;
        }
        const addCard = detailAddCard(strip);
        if (!addCard) {
          restoreDetailOrder(strip, originalKeys);
          resetGesture(item);
          return;
        }
        const candidates = detailItems(strip).filter(candidate => candidate !== dragged);
        const insertIndex = pointerInsertIndex(strip, dragged, event.clientX);
        const anchor = candidates[insertIndex] || addCard;
        strip.insertBefore(dragged, anchor);
        const orderedKeys = detailOrder(strip);
        if (sameDetailOrder(orderedKeys, originalKeys)) {
          resetGesture(item);
          return;
        }
        submitted = true;
        await persistDetailOrder(strip, orderedKeys, originalKeys);
        resetGesture(item);
      }

      function cancelGesture(event, type) {
        restoreCancelledGesture(event, type);
      }

      if (pointerEventsSupported) {
        document.addEventListener('pointermove', event => moveGesture(event, 'pointer'));
        document.addEventListener('pointerup', event => finishGesture(event, 'pointer'));
        document.addEventListener('pointercancel', event => cancelGesture(event, 'pointer'));
      } else {
        document.addEventListener('mousemove', event => moveGesture(event, 'mouse'));
        document.addEventListener('mouseup', event => finishGesture(event, 'mouse'));
      }
      window.addEventListener('blur', () => cancelGesture(null, null));

      detailItems(strip).forEach(item => {
        if (typeof item.setAttribute === 'function') item.setAttribute('draggable', 'false');
        if (pointerEventsSupported) {
          item.addEventListener('pointerdown', event => startGesture(item, event, 'pointer'));
        } else {
          item.addEventListener('mousedown', event => startGesture(item, event, 'mouse'));
        }
      });
    });
  }

  // ── Entry point (idempotent) ──────────────────────────────────────────
  function initProductDetailUI() {
    if (window[INIT_KEY]) return;
    try { window[INIT_KEY] = true; } catch (_) {}
    window.__mediaMutationBusy = false;

    installCollaborator('rememberSelection', rememberSelectionImpl);
    installCollaborator('reloadToSelection', reloadToSelectionImpl);
    installCollaborator('readError', readErrorImpl);

    initSectionTabs();
    initStyleVariantSwitching();
    initFoldedSections();
    initGalleryFilters();
    initGalleryDialogs();
    initDialogs();
    initConfirmMessages();
    initMediaXhrForms();
    initAutoSubmitReplace();
    initHeroVersionCreateForms();
    initDetailPointerSort();
  }

  if (document && document.readyState === 'loading') {
    if (typeof document.addEventListener === 'function') {
      document.addEventListener('DOMContentLoaded', initProductDetailUI);
    } else {
      initProductDetailUI();
    }
  } else {
    initProductDetailUI();
  }
})();
