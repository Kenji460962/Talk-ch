export const DEFAULT_HOUR = 12;
export function isHour(value: number): boolean {
  return Number.isInteger(value) && value >= 0 && value < 24;
}
export function readHour(): number {
  try {
    const value = localStorage.getItem('talk-ch.flight.hour.v1');
    const hour = value === null ? DEFAULT_HOUR : Number(value);
    return isHour(hour) ? hour : DEFAULT_HOUR;
  } catch { return DEFAULT_HOUR; }
}
export function saveHour(hour: number): void {
  if (!isHour(hour)) return;
  try { localStorage.setItem('talk-ch.flight.hour.v1', String(hour)); } catch { /* optional storage */ }
}
