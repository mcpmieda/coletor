/** Ascending order of fixed-width text ("HH:MM", "AAAA-MM"): the same code-unit order `.sort()` uses. */
export const byText = (a: string, b: string) => (a < b ? -1 : Number(a > b));

/** Ascending numeric order (`.sort()` alone compares numbers as text: 10 would come before 9). */
export const byNumber = (a: number, b: number) => a - b;
