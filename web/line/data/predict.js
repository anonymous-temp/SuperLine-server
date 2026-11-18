/**
 * Incremental NDJSON forecast reader. onLine is awaited for each parsed record,
 * allowing the chart to paint meta, path, summary and end batches as they arrive.
 */
export async function readNdjson(response, onLine) {
  if (!response.ok) throw new Error(`Forecast request failed: ${response.status}`);
  if (!response.body) throw new Error('Forecast response has no stream');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  const consume = async (line) => {
    const trimmed = line.trim();
    if (trimmed) await onLine(JSON.parse(trimmed));
  };
  try {
    while (true) {
      const { done, value } = await reader.read();
      pending += decoder.decode(value, { stream: !done });
      const lines = pending.split('\n');
      pending = done ? '' : lines.pop();
      for (const line of lines) await consume(line);
      if (done) break;
    }
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
}

export async function streamPredict(request, onLine, options = {}) {
  const fetchFn = options.fetchFn || fetch;
  const response = await fetchFn(options.url || '/wm/v1/predict', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ...request, stream: true }),
    signal: options.signal,
  });
  await readNdjson(response, onLine);
}
