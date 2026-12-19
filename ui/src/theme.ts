import { useEffect } from 'react';
export type ThemeMode = 'system' | 'light' | 'dark';
export function paintTheme(mode: ThemeMode) {
  const dark = mode === 'dark' || (mode === 'system' && matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.classList.toggle('dark', dark);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}
/** Paints the mode and keeps "system" following the Windows theme; nothing while it is unknown. */
export function usePaintedTheme(mode: ThemeMode | undefined) {
  useEffect(() => {
    if (!mode) return;
    paintTheme(mode);
    const media = matchMedia('(prefers-color-scheme: dark)');
    const listener = () => paintTheme(mode);
    media.addEventListener('change', listener);
    return () => media.removeEventListener('change', listener);
  }, [mode]);
}
/** The theme saved on this computer; the one of Windows when the Coletor does not say (a protected
 *  answer: refused until the access is confirmed). */
export async function savedTheme(): Promise<ThemeMode> {
  try {
    const reply = await window.pywebview?.api.get_local_settings?.();
    const theme = reply && 'settings' in reply ? reply.settings?.theme : undefined;
    if (theme === 'light' || theme === 'dark' || theme === 'system') return theme;
  } catch { /* Painted as "system" below. */ }
  return 'system';
}
