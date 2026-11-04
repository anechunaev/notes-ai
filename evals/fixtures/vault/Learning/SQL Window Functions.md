# SQL Window Functions

```sql
SELECT user_id, created_at,
       row_number() OVER (PARTITION BY user_id ORDER BY created_at) AS n
FROM orders;
```

- `row_number`, `rank`, `dense_rank` differ on ties
- `lag(x)` and `lead(x)` read the previous and next row
- Running total: `sum(amount) OVER (ORDER BY day)`
