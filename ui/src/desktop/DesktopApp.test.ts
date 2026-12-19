import { expect, test } from 'vitest';
import type { Status } from './bridge';
import { serviceState } from './DesktopApp';

const status = (over: Partial<Status>) => ({ active: true, state: 'ready', ...over }) as Status;

test('the line under the fox never says all is well where nothing starts by itself (19/12/2026)', () => {
  expect(serviceState(status({}))[1]).toBe('Coleta automática ativa');
  expect(serviceState(status({ yearOver: true }))[1]).toBe('Ano letivo encerrado');
  expect(serviceState(status({ state: 'login-required', code: 'SOURCE_LOGIN_FAILED' }))[1]).toBe('Falta entrar no Smecel');
  // A run of either task is a run: the report's and the minute of preparing too.
  expect(serviceState(status({ report: { running: true } as Status['report'] }))[1]).toBe('Coletando agora');
  expect(serviceState(status({ preparing: true, yearOver: true }))[1]).toBe('Coletando agora');
  // What stops everything comes first.
  expect(serviceState(status({ active: false, yearOver: true }))[1]).toBe('Coleta desligada');
  expect(serviceState(status({ localPaused: true, state: 'login-required' }))[1]).toBe('Pausada');
});
