import { createSpaceSource } from './source.js';

export function launchSource() {
  const url = new URL(location.href);
  const source = createSpaceSource({ operatorKey: url.searchParams.get('k') });
  const originalSnapshot = source.snapshot;
  source.snapshot = async (signal) => {
    const result = await originalSnapshot(signal);
    if (url.searchParams.has('k')) {
      url.searchParams.delete('k');
      history.replaceState(history.state, '', url);
    }
    return result;
  };
  return { source, params: url.searchParams };
}
