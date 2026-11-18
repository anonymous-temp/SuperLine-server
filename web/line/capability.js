/** Hardware capability policy: unavailable WebGL and software renderers use 2D. */
export function isSoftwareRenderer(renderer) {
  return /swiftshader|llvmpipe|software/i.test(renderer || '');
}

export function detectFlatMode(search = globalThis.location?.search || '', documentImpl = globalThis.document) {
  if (new URLSearchParams(search).get('mode') === '2d') return { flat: true, reason: 'forced', renderer: '' };
  if (!documentImpl?.createElement) return { flat: true, reason: 'unavailable', renderer: '' };
  const canvas = documentImpl.createElement('canvas');
  let gl;
  try {
    gl = canvas.getContext('webgl2', { failIfMajorPerformanceCaveat: true })
      || canvas.getContext('webgl', { failIfMajorPerformanceCaveat: true });
  } catch {
    return { flat: true, reason: 'unavailable', renderer: '' };
  }
  if (!gl) return { flat: true, reason: 'unavailable', renderer: '' };
  const extension = gl.getExtension('WEBGL_debug_renderer_info');
  const renderer = extension ? gl.getParameter(extension.UNMASKED_RENDERER_WEBGL) : '';
  if (isSoftwareRenderer(renderer)) return { flat: true, reason: 'software', renderer };
  return { flat: false, reason: 'hardware', renderer };
}

/** Load the independently delivered V2 module only when the device can use it. */
export async function mountSpatialView(container, source, options, load = () => import('./space/mount.js')) {
  try {
    const { detectRenderTier, mountSpace } = await load();
    if (!options?.capture && await detectRenderTier?.() === 'software') return null;
    return await mountSpace(container, source, options) || null;
  } catch {
    return null;
  }
}
