// The window's preview (AGENTS.md): the real interface on a synthetic bridge, in a browser. Only
// the dev server loads it (vite.config.ts); the installed program never carries it.
import { SCENES, install, type Scene } from './bridge';

const asked = new URLSearchParams(location.search).get('cena') ?? '';
const scene: Scene = asked in SCENES ? (asked as Scene) : 'pronto';
install(scene);

const picker = document.createElement('select');
picker.setAttribute('aria-label', 'Cena do preview');
picker.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:9999;font:13px system-ui;padding:6px 8px;border-radius:8px;opacity:.9';
for (const [key, label] of Object.entries(SCENES)) picker.add(new Option(`Cena: ${label}`, key, false, key === scene));
picker.onchange = () => { location.search = `?cena=${picker.value}`; };
document.body.append(picker);

await import('../src/main');
