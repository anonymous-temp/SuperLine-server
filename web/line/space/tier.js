let detected;

export function detectRenderTier(makeCanvas) {
  if (!makeCanvas && detected) return detected;
  let tier = 'software';
  let gl;
  try {
    const canvas = makeCanvas ? makeCanvas() : document.createElement('canvas');
    gl = canvas.getContext('webgl2');
    if (gl) {
      const debug = gl.getExtension('WEBGL_debug_renderer_info');
      const renderer = gl.getParameter(debug?.UNMASKED_RENDERER_WEBGL ?? gl.RENDERER);
      tier = /swiftshader|llvmpipe|software/i.test(renderer ?? '') ? 'software' : 'hardware';
    }
  } catch {
    tier = 'software';
  } finally {
    gl?.getExtension('WEBGL_lose_context')?.loseContext();
  }
  if (!makeCanvas) detected = tier;
  return tier;
}
