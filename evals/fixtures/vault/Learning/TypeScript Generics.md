# TypeScript Generics

- `function first<T>(xs: T[]): T | undefined`
- Constraints: `<T extends { id: string }>`
- `keyof T` gives the union of property names; `T[K]` the property type
