import assert from 'node:assert/strict';
import test from 'node:test';
import { mountSpatialView } from '../capability.js';

test('spatial module mounts with the shared source, and missing or software modules fall back', async () => {
  const container = {};
  const source = {};
  const view = { setMode() {} };
  const mountSpace = (element, data, options) => {
    assert.equal(element, container);
    assert.equal(data, source);
    assert.equal(options.mode, 'stage');
    return view;
  };
  assert.equal(await mountSpatialView(container, source, { mode: 'stage' }, async () => ({ mountSpace })), view);
  assert.equal(await mountSpatialView(container, source, {}, async () => ({ detectRenderTier: () => 'software', mountSpace })), null);
  assert.equal(await mountSpatialView(container, source, {}, async () => { throw new Error('missing'); }), null);
});

test('forced flat bypasses detection and unavailable or software WebGL falls back', async () => {
  const { detectFlatMode } = await import('../capability.js');
  const documentWith = (gl) => ({ createElement: () => ({ getContext: () => gl }) });
  assert.equal(detectFlatMode('?mode=2d', {}).reason, 'forced');
  assert.equal(detectFlatMode('', documentWith(null)).reason, 'unavailable');
  assert.equal(detectFlatMode('', documentWith({
    getExtension: () => ({}), getParameter: () => 'Mesa llvmpipe',
  })).reason, 'software');
});


test('capture requests the spatial mount without rejecting a software renderer', async () => {
  const capture = {};
  const space = {};
  const load = async () => ({
    detectRenderTier: () => assert.fail('Capture applies the hardware point budget inside the mount'),
    mountSpace: (_container, _source, options) => {
      assert.equal(options.capture, capture);
      return space;
    },
  });
  assert.equal(await mountSpatialView({}, {}, { capture }, load), space);
});
