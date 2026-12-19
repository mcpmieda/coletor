import { renderToStaticMarkup } from 'react-dom/server';
import { expect, test } from 'vitest';
import Recover from './Recover';

test('a panel that fails to draw is replaced by a notice with a way back, never a blank window', () => {
  expect(renderToStaticMarkup(<Recover><p>painel</p></Recover>)).toBe('<p>painel</p>');
  expect(Recover.getDerivedStateFromError()).toEqual({ failed: true });
  const failed = new Recover({ children: <p>painel</p> });
  failed.state = { failed: true };
  const markup = renderToStaticMarkup(<>{failed.render()}</>);
  expect(markup).toContain('O painel encontrou um erro');
  expect(markup).toContain('Recarregar o painel');
  expect(markup).not.toContain('<p>painel</p>');
});
