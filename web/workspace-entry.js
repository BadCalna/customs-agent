// The old entry pages can still authenticate directly. If that login is for a
// read-only superuser, use the same destination as the server-side entry redirect.
export function redirectReadonlyToDesk(user) {
  if (user?.is_readonly !== true) return false;
  const source = new URLSearchParams(location.search);
  const query = new URLSearchParams();
  for (const key of ["task", "version"]) {
    // Match Django's entry redirect: first value wins; a blank first value is omitted.
    const value = source.get(key);
    if (value) query.set(key, value);
  }
  location.replace("/" + (query.size ? `?${query}` : ""));
  return true;
}
