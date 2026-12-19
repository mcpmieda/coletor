import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test } from 'vitest';
import FoxCompanion from './FoxCompanion';

test('fox is always shown, keyboard reachable, and has no on/off controls', () => {
  const html = renderToStaticMarkup(<FoxCompanion activity="idle" />);
  expect(html).toContain('Fazer carinho na raposa');
  expect(html).not.toContain('Mostrar raposa');expect(html).not.toContain('Animar raposa');
  expect(html).not.toContain('type="checkbox"');
  expect(html).toContain('alt="Raposa vermelha, mascote do coletor"');
});
test('the fox itself writes nothing: what it says is the speech bubble', () => {
  for (const activity of ['idle', 'reading', 'error'] as const)
    expect(renderToStaticMarkup(<FoxCompanion activity={activity} />)).not.toContain('<p>');
});
