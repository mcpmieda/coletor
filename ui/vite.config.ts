import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
// The window loads only its own files: nothing remote, inline or evaluated may run in it. React Aria
// adds <style> elements, hence 'unsafe-inline' for styles alone. Production build only: the dev
// server needs inline scripts for hot reload.
export const CSP = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'";
const contentSecurityPolicy: Plugin = { name: 'coletor-csp', apply: 'build',
  transformIndexHtml: () => [{ tag: 'meta', attrs: { 'http-equiv': 'Content-Security-Policy', content: CSP }, injectTo: 'head-prepend' }] };
// React Aria carries its own strings in 34 languages and the interface speaks one (main.tsx sets
// pt-BR for all of it). An emptied language is skipped by its dictionary; en-US stays as its fallback.
const LANGUAGES = new Set(['pt-BR', 'en-US']);
export function emptiedLanguage(id: string): boolean {
  const language = /[\\/]node_modules[\\/]react-(?:aria|stately|aria-components)[\\/]dist[\\/].*[\\/]([a-z]{2}-[A-Z]{2})\.mjs$/.exec(id)?.[1];
  return !!language && !LANGUAGES.has(language);
}
const ownLanguageOnly: Plugin = { name: 'coletor-languages', apply: 'build', enforce: 'pre',
  load: id => (emptiedLanguage(id) ? 'export default undefined;' : null) };
// index.css imports HeroUI's component styles one by one. A component whose classes reach the built
// interface without its stylesheet would show unstyled: the build stops and names it.
const CLASS = /[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?:__[a-z0-9-]+)?(?:--[a-z0-9-]+)?/g;
export function missingHeroStyles(code: string, imported: string[], sheets: Record<string, string>): string[] {
  const tokens = new Set(code.match(CLASS));
  return Object.keys(sheets).filter(name => !imported.includes(name)
    && (sheets[name].match(new RegExp(`\\.${CLASS.source}`, 'g')) ?? []).map(found => found.slice(1))
      .some(found => (found === name || found.startsWith(`${name}__`) || found.startsWith(`${name}--`)) && tokens.has(found)));
}
let root = '';
const heroStylesComplete: Plugin = { name: 'coletor-hero-styles', apply: 'build',
  configResolved(config) { root = config.root; },
  async generateBundle(_, bundle) {
    const folder = `${root}/node_modules/@heroui/styles/dist/components`;
    const sheets: Record<string, string> = {};
    for (const file of await this.fs.readdir(folder))
      if (file.endsWith('.css') && file !== 'index.css') sheets[file.slice(0, -4)] = await this.fs.readFile(`${folder}/${file}`, { encoding: 'utf8' });
    const own = await this.fs.readFile(`${root}/src/index.css`, { encoding: 'utf8' });
    const imported = [...own.matchAll(/@heroui\/styles\/components\/([a-z-]+)\.css/g)].map(found => found[1]);
    const code = Object.values(bundle).map(chunk => (chunk.type === 'chunk' ? chunk.code : '')).join('\n');
    const missing = missingHeroStyles(code, imported, sheets);
    if (missing.length) this.error(`ui/src/index.css must import the HeroUI styles of: ${missing.join(', ')}`);
  } };
// The dev server opens the window's preview: the interface on a synthetic bridge (ui/preview, see
// AGENTS.md). The page itself works only inside the Coletor, and the build takes it as it is.
const previewInDev: Plugin = { name: 'coletor-preview', apply: 'serve',
  transformIndexHtml: html => html.replace('/src/main.tsx', '/preview/main.ts') };
export default defineConfig({
  plugins: [ownLanguageOnly, react(), tailwindcss(), contentSecurityPolicy, heroStylesComplete, previewInDev],
  base: './',
  server: { host: '127.0.0.1', port: 5173, strictPort: true },
});
