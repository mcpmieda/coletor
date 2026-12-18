import { describe, expect, it } from 'vitest';
import { byNumber, byText } from './order';

describe('order', () => {
  it('sorts fixed-width text exactly as the default sort did', () => {
    const times = ['13:05', '07:30', '00:00', '23:59', '07:05'];
    expect([...times].sort(byText)).toEqual([...times].sort());
    expect(['2026-11', '2026-02', '2025-12'].sort(byText)).toEqual(['2025-12', '2026-02', '2026-11']);
    expect(byText('07:30', '07:30')).toBe(0);
  });

  it('sorts numbers by value', () => {
    expect([6, 0, 3].sort(byNumber)).toEqual([0, 3, 6]);
    expect([10, 9, 1].sort(byNumber)).toEqual([1, 9, 10]);
  });
});
