/** Same-origin JSON helpers shared by panels and the view coordinator. */
export async function getJson(url, options = {}) {
  const response = await (options.fetchFn || fetch)(url, {
    credentials: 'same-origin', cache: 'no-store', signal: options.signal,
  });
  if (!response.ok) throw new Error(`Request failed: ${response.status}`);
  return response.json();
}

export async function postJson(url, body, options = {}) {
  const response = await (options.fetchFn || fetch)(url, {
    method: 'POST', credentials: 'same-origin', signal: options.signal,
    headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`Request failed: ${response.status}`);
  return response.json();
}
