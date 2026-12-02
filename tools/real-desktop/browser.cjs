'use strict';

const { chromium } = require('playwright-core');
const { failure } = require('./desktop.cjs');
const { httpUrl } = require('./protocol.cjs');

// Chrome runs this bridge in an isolated world. Its document and element references
// stay inside the renderer and can be checked in the same task as a DOM action.
function createBridge() {
  const originalDocument = document;
  const originalHref = location.href;
  const targets = new Map();
  function nativeActivation(target) {
    const anchor = target.closest('a[href], area[href]');
    const control = target.closest('button, input');
    const form = control && ['submit', 'image'].includes(control.type) ? control.form : null;
    return { anchor, control, form };
  }
  function witness(target) {
    const label = target.closest('label');
    const labelControl = label?.control || null;
    return {
      target, label, labelControl, direct: nativeActivation(target),
      delegated: labelControl ? nativeActivation(labelControl) : null,
    };
  }
  function sameActivation(original, current) {
    return original?.anchor === current?.anchor && original?.control === current?.control &&
      original?.form === current?.form;
  }
  function approvedActivation({ anchor, control, form }, origin) {
    const destinations = [];
    if (anchor) destinations.push(anchor.href);
    if (form) {
      const action = control.hasAttribute('formaction') ?
        control.getAttribute('formaction') : Element.prototype.getAttribute.call(form, 'action');
      destinations.push(action || location.href);
    }
    return destinations.every(destination => {
      const url = new URL(destination, document.baseURI);
      return url.origin === origin && ['http:', 'https:'].includes(url.protocol) &&
        !url.username && !url.password;
    });
  }

  return {
    action(kind, selector, value, href, origin) {
      if (window.top !== window || document !== originalDocument || location.origin !== origin ||
          location.href !== originalHref || location.href !== href) return { error: 'document-changed' };
      const visible = node => node.checkVisibility({
        visibilityProperty: true, opacityProperty: true,
      });
      if (kind === 'inspect') {
        const items = [];
        targets.clear();
        for (const node of document.querySelectorAll(
          'a[href],button,input,textarea,select,[contenteditable="true"],[role]'
        )) {
          if (!visible(node)) continue;
          const id = node.getAttribute('id');
          const css = id ? '#' + CSS.escape(id) : undefined;
          const unique = css && document.querySelectorAll(css).length === 1;
          if (unique) targets.set(css, witness(node));
          items.push({
            tag: node.localName,
            role: (node.getAttribute('role') || '').slice(0, 80),
            label: (node.getAttribute('aria-label') || node.innerText ||
                    node.getAttribute('placeholder') || '').trim().slice(0, 180),
            ...(unique ? { selector: css } : {}),
          });
          if (items.length === 60) break;
        }
        return { title: document.title.slice(0, 240), items };
      }
      let nodes;
      try {
        nodes = document.querySelectorAll(selector);
      } catch {
        return { error: 'invalid-selector' };
      }
      if (nodes.length !== 1) return { error: 'target-not-unique' };
      const [target] = nodes;
      if (!(target instanceof HTMLElement) || !target.isConnected || !visible(target)) {
        return { error: 'target-not-visible' };
      }
      if (kind === 'inspect-target') {
        if (targets.size >= 128 && !targets.has(selector)) {
          return { error: 'target-limit-reached' };
        }
        targets.set(selector, witness(target));
        return { tag: target.localName, selector };
      }
      if (kind === 'read') {
        return { text: (target.innerText || '').slice(0, 8000) };
      }
      const original = targets.get(selector);
      if (!original) return { error: 'target-inspect-required' };
      if (original.target !== target) return { error: 'target-changed' };
      if (target.matches(':disabled') || target.getAttribute('aria-disabled') === 'true') {
        return { error: 'target-disabled' };
      }
      if (kind === 'click') {
        const current = witness(target);
        if (original.label !== current.label || original.labelControl !== current.labelControl ||
            !sameActivation(original.direct, current.direct) ||
            !sameActivation(original.delegated, current.delegated)) return { error: 'target-changed' };
        if (!approvedActivation(current.direct, origin) ||
            (current.delegated && !approvedActivation(current.delegated, origin))) {
          return { error: 'origin-not-approved' };
        }
        HTMLElement.prototype.click.call(target);
        return {};
      }
      if (target instanceof HTMLInputElement) {
        if (target.readOnly || !['text', 'search', 'email', 'url', 'tel', 'number'].includes(target.type)) {
          return { error: 'unsupported-input-target' };
        }
        const { get, set } = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
        const previous = get.call(target);
        set.call(target, value);
        if (target.type === 'number' && get.call(target) !== value) {
          set.call(target, previous);
          return { error: 'input-value-rejected' };
        }
      } else if (target instanceof HTMLTextAreaElement && !target.readOnly) {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(target, value);
      } else if (target.isContentEditable) {
        target.textContent = value;
      } else {
        return { error: 'unsupported-input-target' };
      }
      target.dispatchEvent(new Event('input', { bubbles: true }));
      target.dispatchEvent(new Event('change', { bubbles: true }));
      return {};
    },
  };
}

async function browser(root, desktop, origin, chrome) {
  const context = await chromium.launchPersistentContext(root + '/profile', {
    ...(chrome ? { executablePath: chrome } : { channel: 'chrome' }),
    env: desktop.env,
    headless: false,
    viewport: null,
    chromiumSandbox: true,
    acceptDownloads: false,
    timeout: 12000,
    handleSIGINT: false,
    handleSIGTERM: false,
    handleSIGHUP: false,
    args: ['--ozone-platform=x11'],
  });
  let binding = null;
  let epoch = 0;
  const objects = new Set();
  try {
    const pages = context.pages();
    if (pages.length !== 1 || pages[0].url() !== 'about:blank') {
      throw failure('unexpected-browser-pages');
    }
    const [page] = pages;
    const cdp = await context.newCDPSession(page);
    context.on('page', other => {
      if (other !== page) void other.close().catch(() => {});
    });
    function invalidate() {
      binding = null;
      epoch++;
    }
    page.on('framenavigated', frame => {
      if (frame === page.mainFrame()) invalidate();
    });

    function checkOrigin() {
      if (page.isClosed() || new URL(page.url()).origin !== origin) {
        throw failure('origin-not-approved');
      }
    }

    async function bind() {
      checkOrigin();
      const version = epoch;
      const href = page.url();
      const { frameTree } = await cdp.send('Page.getFrameTree');
      const { executionContextId } = await cdp.send('Page.createIsolatedWorld', {
        frameId: frameTree.frame.id, worldName: 'real-desktop',
      });
      const created = await cdp.send('Runtime.evaluate', {
        expression: '(' + createBridge.toString() + ')()', contextId: executionContextId,
      });
      const objectId = created.result.objectId;
      if (!objectId || created.exceptionDetails) throw failure('document-unavailable');
      const stale = Array.from(objects);
      objects.add(objectId);
      await Promise.allSettled(stale.map(async id => {
        objects.delete(id);
        await cdp.send('Runtime.releaseObject', { objectId: id });
      }));
      if (version !== epoch || page.url() !== href) throw failure('document-changed');
      binding = { objectId, href, epoch: version };
    }

    async function action(kind, selector, value) {
      checkOrigin();
      if (!binding || binding.epoch !== epoch || binding.href !== page.url()) {
        throw failure('inspect-required');
      }
      const pin = binding;
      let response;
      try {
        response = await cdp.send('Runtime.callFunctionOn', {
          objectId: pin.objectId,
          functionDeclaration: 'function (...args) { return this.action(...args); }',
          arguments: [kind, selector, value, pin.href, origin].map(value => ({ value })),
          returnByValue: true,
        });
      } catch (error) {
        if (pin.epoch !== epoch || pin.href !== page.url()) throw failure('document-changed');
        throw error;
      }
      if (response.exceptionDetails || !response.result.value) throw failure('document-unavailable');
      const result = response.result.value;
      if (result.error) throw failure(result.error);
      return result;
    }

    return {
      context,
      async open(url) {
        if (httpUrl(url).origin !== origin) throw failure('origin-not-approved');
        invalidate();
        await page.goto(url, { timeout: 8000, waitUntil: 'domcontentloaded' });
        checkOrigin();
        return {};
      },
      async inspect(selector) {
        if (selector) return action('inspect-target', selector);
        await bind();
        return action('inspect');
      },
      action,
      invalidate,
      close: () => context.close(),
    };
  } catch (error) {
    await context.close();
    throw error;
  }
}

module.exports = { browser };
