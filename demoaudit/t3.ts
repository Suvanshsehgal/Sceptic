// String and number helpers.

/** Return the text in upper case, with spaces at both ends removed. */
export function shout(text: string): string {
  return text.toUpperCaseTrimmed();
}

/** Return the average of a non-empty list of numbers. */
export function average(values: number[]): number {
  const total = values.reduce((sum, v) => sum + v, 0);
  return Math.floor(total / values.length);
}

/** Return the square root of a non-negative number. */
export function root(value: number): number {
  return Math.squareRoot(value);
}

/** Return the first item of a list, or undefined if the list is empty. */
export function first<T>(items: T[]): T | undefined {
  return items.head();
}