import { afterEach, expect, test, vi } from 'vitest';
import { savedTheme } from './theme';
afterEach(() => vi.unstubAllGlobals());

const answering = (get_local_settings: () => Promise<unknown>) => vi.stubGlobal('window', { pywebview: { api: { get_local_settings } } });

test('the saved theme is the one the Coletor answers', async () => {
  for (const theme of ['light', 'dark', 'system']) {
    answering(async () => ({ settings: { schemaVersion: 1, theme } }));
    expect(await savedTheme()).toBe(theme);
  }
});

test('a refused, failed or unknown answer leaves the theme of Windows', async () => {
  answering(async () => ({ error: 'Entre no Ecossistema.', code: 'ACCESS_REQUIRED' }));
  expect(await savedTheme()).toBe('system');
  answering(async () => ({ settings: { theme: 'sepia' } }));
  expect(await savedTheme()).toBe('system');
  answering(() => Promise.reject(new Error('native detail')));
  expect(await savedTheme()).toBe('system');
  vi.stubGlobal('window', {});
  expect(await savedTheme()).toBe('system');
});
