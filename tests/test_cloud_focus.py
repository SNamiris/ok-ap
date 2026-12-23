"""Run the cloud input guard with a local canvas and Playwright's bundled Node."""

import os
import subprocess
import unittest
from pathlib import Path

import playwright

NODE = Path(playwright.__file__).parent / "driver" / ("node.exe" if os.name == "nt" else "node")
GUARD = Path(__file__).parents[1] / "cloud/input_guard.js"

DOM = """
import assert from 'node:assert/strict';

const listeners = {};
const window = {addEventListener(type, callback) { (listeners[type] ??= []).push(callback); }};
function emit(type, event) {
  event.type = type;
  for (const callback of listeners[type]) callback(event);
}
const top = window, location = {origin: 'https://azurpromilia.manjuu.com', pathname: '/cloudgame/play'};
const innerWidth = 1920, innerHeight = 1080, getComputedStyle = () => ({});
let now = 0, focused = 0, blurred = 0;
const performance = {now: () => now, timeOrigin: Date.now()};
class FocusEvent extends Event {}
class KeyboardEvent {}
const body = {closest: () => null, isConnected: true};
const host = {
  closest: () => null, querySelector: () => canvas,
  contains: el => el === host || el === canvas || el.inHost
};
function newCanvas() {
  return {
    tagName: 'CANVAS', width: 1920, height: 1080, isConnected: true,
    getBoundingClientRect: () => ({x:0, y:0, width:1920, height:1080}),
    closest: () => null, contains(el) { return el === this; },
    hasAttribute() { return this.tabIndex != null; },
    setAttribute(name, value) { if (name === 'tabindex') this.tabIndex = value; },
    blur() { blurred++; document.activeElement = body; emit('blur', {target:this}); },
    focus() {
      if (document.activeElement === this) return;
      assert.equal(this.tabIndex, '-1');
      document.activeElement = this;
      this.dispatchEvent(new FocusEvent('focus'));
    },
    dispatchEvent(event) { assert.equal(event.type, 'focus'); focused++; }
  };
}
let canvas = newCanvas();
const document = {
  body, activeElement: body, getElementById: () => host, elementFromPoint: () => canvas
};
const arm = (id = 'key:Escape', until = null) => window.__okApArm('down', id, 0, 0, until);
const release = (id, grant) => window.__okApReleaseState(id, grant.stamp, grant.token, 0, 0);
async function deliver(id, grant, action = 'down') {
  const key = id.startsWith('key:');
  const type = (key ? 'key' : 'mouse') + action;
  const target = key ? document.activeElement : canvas;
  emit(type, Object.assign(key ? new KeyboardEvent() : {}, {
    target, code:id.slice(4), composedPath: () => target === body ? [body] : [target, host, body],
    isTrusted:true, timeStamp:grant.token * 1000 - performance.timeOrigin,
    button:0, buttons:grant.buttons, clientX:grant.x, clientY:grant.y,
    preventDefault() {}, stopImmediatePropagation() {}
  }));
  return window.__okApReceived(action, id, grant.token);
}
async function tap(id = 'key:Escape') {
  const grant = arm(id);
  assert.ok(grant);
  assert.ok(await deliver(id, grant));
  assert.ok(await deliver(id, release(id, grant), 'up'));
}
"""


class CloudFocusTests(unittest.TestCase):
    def run_guard(self, scenario):
        result = subprocess.run(
            [NODE, "--input-type=module", "-"],
            input=DOM + GUARD.read_text(encoding="utf-8") + ";\n" + scenario,
            encoding="utf-8",
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hotkeys_restore_focus_after_blur_or_leave_even_with_active_canvas(self):
        self.run_guard("""
            window.__okApSurface();
            now = 2000;
            await tap();
            assert.equal(document.activeElement, canvas);
            document.activeElement = host;
            await tap('key:KeyE');
            assert.equal(document.activeElement, canvas);
            await tap();
            assert.equal(focused, 2);
            for (const [type, target] of [['mouseleave', canvas], ['mouseleave', host], ['blur', window]]) {
              emit(type, {target});
              const count = focused;
              await tap();
              assert.equal(focused, count + 1);
            }
            assert.equal(blurred, 3);
        """)

    def test_recover_during_hold_without_losing_the_key_or_moving_mouse_focus(self):
        self.run_guard("""
            window.__okApSurface();
            now = 2000;
            const w = arm('key:KeyW');
            assert.ok(await deliver('key:KeyW', w));
            emit('mouseleave', {target:canvas});
            await tap();
            assert.equal(focused, 2);
            assert.equal(blurred, 0);
            assert.ok(await deliver('key:KeyW', release('key:KeyW', w), 'up'));
            canvas.blur();
            const mouse = arm('mouse:left');
            assert.ok(await deliver('mouse:left', mouse));
            await tap('key:KeyE');
            assert.equal(arm('key:KeyM'), null);
            assert.equal(document.activeElement, body);
            assert.ok(await deliver('mouse:left', release('mouse:left', mouse), 'up'));
        """)

    def test_editors_external_controls_and_redirected_focus_block_keydown(self):
        self.run_guard("""
            for (const tag of ['input', 'textarea', 'iframe', '[contenteditable]', 'button', 'a[href]', 'outside']) {
              const el = {inHost:tag !== 'outside', closest: selector => selector.split(',').includes(tag) ? el : null};
              document.activeElement = el;
              assert.equal(arm(), null);
              assert.equal(document.activeElement, el);
            }
            assert.equal(focused, 0);
            document.activeElement = body;
            const pending = arm();
            const editor = {inHost:true, closest: () => editor};
            document.activeElement = editor;
            assert.equal(await deliver('key:Escape', pending), false);
            document.activeElement = canvas;
            canvas.blur = () => { document.activeElement = editor; };
            assert.equal(arm(), null);
            assert.equal(document.activeElement, editor);
        """)

    def test_replaced_surface_retries_focus_and_rejects_expired_keydown(self):
        self.run_guard("""
            const w = arm('key:KeyW');
            assert.ok(await deliver('key:KeyW', w));
            now = 2000;
            canvas = newCanvas();
            document.activeElement = body;
            assert.equal(release('key:KeyW', w), 'replaced');
            const focus = canvas.focus;
            canvas.focus = () => {};
            assert.equal(arm(), null);
            canvas.focus = focus;
            assert.ok(arm());
            const late = arm('key:Escape', Date.now() - 1);
            assert.equal(focused, 3);
            assert.equal(await deliver('key:Escape', late), false);
            assert.equal(release('key:Escape', late), 'unpressed');
        """)
