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
// index.css imports HeroUI's component styles one by one, and HeroUI keeps each component's classes
// in a module of its own that reaches the bundle only with the component. The build stops and names
// a sheet that is missing (the component would show unstyled) or that nothing uses any more.
export function heroStyles(modules: string[]): string[] {
  return [...new Set(modules.map(id => /[\\/]@heroui[\\/]styles[\\/]dist[\\/]components[\\/]([a-z-]+)[\\/]\1\.styles\.js$/.exec(id)?.[1])
    .filter(name => name !== undefined))].sort((a, b) => a.localeCompare(b));
}
let root = '';
const heroStylesComplete: Plugin = { name: 'coletor-hero-styles', apply: 'build',
  configResolved(config) { root = config.root; },
  async generateBundle(_, bundle) {
    const used = heroStyles(Object.values(bundle).flatMap(chunk => (chunk.type === 'chunk'
      ? Object.entries(chunk.modules).filter(([, module]) => module.renderedLength > 0).map(([id]) => id) : [])));
    const own = await this.fs.readFile(`${root}/src/index.css`, { encoding: 'utf8' });
    const imported = [...own.matchAll(/@heroui\/styles\/components\/([a-z-]+)\.css/g)].map(found => found[1]);
    const missing = used.filter(name => !imported.includes(name));
    const unused = imported.filter(name => !used.includes(name));
    if (missing.length) this.error(`ui/src/index.css must import the HeroUI styles of: ${missing.join(', ')}`);
    if (unused.length) this.error(`ui/src/index.css imports HeroUI styles that nothing uses: ${unused.join(', ')}`);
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
